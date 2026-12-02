"""Gemini 한도 소진 플래그의 Redis 저장소(#148). 워커 여러 프로세스가 플래그를 함께 본다.

`infra/gemini`의 `QuotaFlagStore` 계약을 따른다. gemini.py에 두지 않은 까닭은 CLI·테스트처럼
메모리 저장소만 쓰는 쪽이 Redis를 import하지 않게 하려는 것이다
(infra는 바깥 시스템마다 모듈을 둔다).

키는 `cloze:gemini:quota:<모델 이름>`, 값은 만료 시각(UTC 유닉스 밀리초)이다. 키에 같은 시각까지의
TTL을 걸어 만료 뒤에는 Redis가 지운다. 저장소가 멈춰도 Gemini 호출이 오래 막히지 않도록
연결·응답을 짧게 기다리고 재시도하지 않으며, 실패하면 플래그가 없는 것으로 본다(fail-open).
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

logger = logging.getLogger(__name__)

KEY_PREFIX = "cloze:gemini:quota:"
# 한 번의 조회·설정이 Gemini 호출 경로를 막는 최대 시간. 같은 컴퓨터·같은 망의 Redis는 수 ms 안에
# 답하므로, 이보다 늦으면 멈춘 것으로 보고 플래그 없이 진행한다 [가설].
DEFAULT_TIMEOUT_S = 0.5

# 이미 같거나 더 늦은 만료가 있으면 그대로 두고, 아니면 새 만료와 TTL로 덮어쓴다.
# 비교와 쓰기를 한 스크립트로 묶어 Redis 안에서 원자적으로 실행한다.
_SET_LATER_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]))
if current and current >= tonumber(ARGV[1]) then
  return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
return 1
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_ms(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)


class RedisQuotaFlagStore:
    """Redis 플래그 저장소. 예외를 올리지 않는다(조회 실패는 None, 설정 실패는 WARNING 로그).

    로그에는 예외 종류만 남긴다. Redis 예외 메시지에는 접속 주소가 들어갈 수 있다.
    """

    def __init__(
        self,
        client: Redis,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """client는 이 저장소가 닫는다(`aclose`). clock은 TTL 계산용이며 테스트가 고정할 때 쓴다."""
        self._client = client
        self._timeout_s = timeout_s
        self._clock = clock if clock is not None else _utc_now
        self._set_later = client.register_script(_SET_LATER_SCRIPT)

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        clock: Callable[[], datetime] | None = None,
    ) -> "RedisQuotaFlagStore":
        """`Settings.redis_url`로 만든다. 연결은 첫 호출 때 맺는다.

        redis-py는 기본으로 연결 오류를 세 번 다시 시도하므로 재시도를 끈다. 다시 시도하는 동안
        Gemini 호출이 기다리게 되고, 플래그를 못 읽어도 Gemini를 부르는 쪽으로 가면 되기 때문이다.
        """
        client: Redis = Redis.from_url(
            url,
            socket_connect_timeout=timeout_s,
            socket_timeout=timeout_s,
            retry=Retry(NoBackoff(), 0),
        )
        return cls(client, timeout_s=timeout_s, clock=clock)

    @staticmethod
    def key(model: str) -> str:
        return KEY_PREFIX + model

    async def get_until(self, key: str) -> datetime | None:
        """만료 시각(UTC)을 돌려준다. 없거나 읽지 못하면 None."""
        try:
            async with asyncio.timeout(self._timeout_s):
                raw = await self._client.get(self.key(key))
            return None if raw is None else datetime.fromtimestamp(int(raw) / 1000, UTC)
        except Exception as error:  # 계약상 어떤 실패도 올리지 않는다.
            logger.warning("한도 플래그 조회 실패(플래그 없음으로 진행): %s", type(error).__name__)
            return None

    async def set_until(self, key: str, until: datetime) -> None:
        """두 만료 중 늦은 쪽을 남긴다. TTL은 until까지 남은 시간이고, 이미 지났으면 쓰지 않는다."""
        until_ms = _to_ms(until)
        ttl_ms = until_ms - _to_ms(self._clock())
        if ttl_ms <= 0:
            return
        try:
            async with asyncio.timeout(self._timeout_s):
                await self._set_later(keys=[self.key(key)], args=[until_ms, ttl_ms])
        except Exception as error:  # 계약상 어떤 실패도 올리지 않는다.
            logger.warning("한도 플래그 설정 실패: %s", type(error).__name__)

    async def aclose(self) -> None:
        """연결을 닫는다. 실패해도 올리지 않는다(종료 경로를 막지 않는다)."""
        try:
            await self._client.aclose()
        except Exception as error:  # 종료 경로를 막지 않는다.
            logger.warning("한도 플래그 저장소 종료 실패: %s", type(error).__name__)
