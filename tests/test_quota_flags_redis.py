"""한도 플래그 Redis 저장소(#148). 실제 Gemini는 부르지 않는다.

실제 Redis가 필요한 테스트는 DB 테스트와 같이 로컬에 Redis가 없으면 건너뛰고, CI에서는 실패시킨다
(CI는 Redis를 서비스로 띄운다). 연결 실패·멈춤 테스트는 Redis 없이 돈다.
"""

import asyncio
import logging
import os
import random
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import errors
from redis.asyncio import Redis
from redis.exceptions import RedisError

from cloze.config import Settings
from cloze.core.errors import LLMQuotaExhausted
from cloze.infra.gemini import GeminiClient, JSONObject, LLMAttempt, QuotaFlagStore
from cloze.infra.quota_flags import KEY_PREFIX, RedisQuotaFlagStore

REDIS_URL = Settings().redis_url
NOW = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
SCHEMA: JSONObject = {"type": "object", "required": ["ok"]}


@asynccontextmanager
async def redis_store(
    clock: Callable[[], datetime] | None = None,
) -> AsyncIterator[tuple[RedisQuotaFlagStore, Redis, str]]:
    """실제 Redis에 붙은 저장소, 확인용 클라이언트, 이 테스트만 쓰는 모델 이름을 준다."""
    client = Redis.from_url(REDIS_URL, socket_connect_timeout=2)
    try:
        await client.ping()
    except (RedisError, OSError):
        await client.aclose()
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 Redis가 없다: docker compose up -d redis")
    model = f"test-{uuid.uuid4().hex}"
    store = RedisQuotaFlagStore(client, clock=clock)
    try:
        yield store, client, model
    finally:
        await client.delete(RedisQuotaFlagStore.key(model))
        await store.aclose()


def test_store_satisfies_protocol() -> None:
    store: QuotaFlagStore = RedisQuotaFlagStore.from_url(REDIS_URL)
    assert RedisQuotaFlagStore.key("gemini-x") == "cloze:gemini:quota:gemini-x"
    assert KEY_PREFIX == "cloze:gemini:quota:"
    del store


def test_missing_key_is_none() -> None:
    async def scenario() -> None:
        async with redis_store() as (store, _, model):
            assert await store.get_until(model) is None

    asyncio.run(scenario())


def test_set_then_get_and_ttl() -> None:
    """저장한 만료 시각을 그대로 돌려주고, 키에는 until까지 남은 시간만큼 TTL이 걸린다."""

    async def scenario() -> None:
        async with redis_store(clock=lambda: NOW) as (store, client, model):
            until = NOW + timedelta(seconds=60)
            await store.set_until(model, until)
            assert await store.get_until(model) == until
            ttl_ms = await client.pttl(RedisQuotaFlagStore.key(model))
            assert 59_000 < ttl_ms <= 60_000

    asyncio.run(scenario())


def test_earlier_until_does_not_shorten() -> None:
    async def scenario() -> None:
        async with redis_store(clock=lambda: NOW) as (store, client, model):
            later = NOW + timedelta(hours=8)
            await store.set_until(model, later)
            await store.set_until(model, NOW + timedelta(minutes=15))
            assert await store.get_until(model) == later
            # TTL도 줄지 않는다.
            assert await client.pttl(RedisQuotaFlagStore.key(model)) > 7 * 3600 * 1000

    asyncio.run(scenario())


def test_later_until_extends() -> None:
    async def scenario() -> None:
        async with redis_store(clock=lambda: NOW) as (store, client, model):
            await store.set_until(model, NOW + timedelta(minutes=15))
            later = NOW + timedelta(hours=8)
            await store.set_until(model, later)
            assert await store.get_until(model) == later
            assert await client.pttl(RedisQuotaFlagStore.key(model)) > 7 * 3600 * 1000

    asyncio.run(scenario())


def test_past_until_is_not_stored() -> None:
    async def scenario() -> None:
        async with redis_store(clock=lambda: NOW) as (store, client, model):
            await store.set_until(model, NOW)
            await store.set_until(model, NOW - timedelta(seconds=1))
            assert await client.exists(RedisQuotaFlagStore.key(model)) == 0
            assert await store.get_until(model) is None

    asyncio.run(scenario())


def test_concurrent_sets_keep_latest() -> None:
    """여러 프로세스 흉내: 연결 풀이 다른 저장소 다섯이 섞인 순서로 동시에 써도
    가장 늦은 값이 남는다."""

    async def scenario() -> None:
        async with redis_store(clock=lambda: NOW) as (first, _, model):
            others = [RedisQuotaFlagStore.from_url(REDIS_URL, clock=lambda: NOW) for _ in range(4)]
            stores = [first, *others]
            untils = [NOW + timedelta(seconds=10 * i) for i in range(1, 101)]
            random.Random(148).shuffle(untils)
            try:
                await asyncio.gather(
                    *(stores[i % len(stores)].set_until(model, u) for i, u in enumerate(untils))
                )
            finally:
                for store in others:
                    await store.aclose()
            assert await first.get_until(model) == max(untils)

    asyncio.run(scenario())


# --- Redis 없이 도는 실패 경로 ---


def test_unreachable_redis_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    """연결할 수 없으면 조회는 None, 설정은 예외 없이 끝나고, 로그에 주소·비밀번호가 없다."""
    # 1번 포트는 열려 있지 않다. 비밀번호는 로그에 새는지 보려고 넣었다.
    store = RedisQuotaFlagStore.from_url(
        "redis://:leak-check-pw@127.0.0.1:1/0", timeout_s=0.3, clock=lambda: NOW
    )

    async def scenario() -> datetime | None:
        try:
            await store.set_until("gemini-x", NOW + timedelta(hours=1))
            return await store.get_until("gemini-x")
        finally:
            await store.aclose()

    with caplog.at_level(logging.WARNING, logger="cloze.infra.quota_flags"):
        assert asyncio.run(scenario()) is None
    assert len(caplog.records) == 2
    assert "leak-check-pw" not in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_stalled_redis_is_bounded_by_timeout() -> None:
    """연결은 받지만 답하지 않는 Redis에서도 짧은 제한 시간 안에 플래그 없음으로 끝난다."""

    async def scenario() -> tuple[datetime | None, float]:
        held: list[asyncio.StreamWriter] = []

        async def accept_and_stall(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            held.append(writer)

        server = await asyncio.start_server(accept_and_stall, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        store = RedisQuotaFlagStore.from_url(f"redis://127.0.0.1:{port}/0", timeout_s=0.2)
        try:
            started = monotonic()
            await store.set_until("gemini-x", datetime.now(UTC) + timedelta(hours=1))
            result = await store.get_until("gemini-x")
            return result, monotonic() - started
        finally:
            await store.aclose()
            for writer in held:
                writer.close()
            server.close()
            await server.wait_closed()

    result, elapsed = asyncio.run(scenario())
    assert result is None
    # 호출 두 번에 각각 0.2초 제한. 재시도가 켜져 있으면 이보다 훨씬 길어진다.
    assert elapsed < 1.5


# --- GeminiClient에 주입 ---


def per_day_429() -> errors.APIError:
    details: list[dict[str, Any]] = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
        }
    ]
    return errors.APIError(429, {"error": {"code": 429, "details": details}})


def fake_client(
    model: str, store: QuotaFlagStore, responses: list[Any]
) -> tuple[GeminiClient, MagicMock]:
    """가짜 전송을 붙인 클라이언트. .env를 읽지 않아 API 키가 없다."""
    transport = MagicMock()
    transport.generate = AsyncMock(side_effect=responses)
    transport.aclose = AsyncMock()
    settings = Settings(**dict[str, Any](_env_file=None, gemini_model=model))
    return GeminiClient(settings, transport=transport, quota_flags=store), transport


def test_gemini_client_skips_call_when_redis_flag_is_set() -> None:
    """Redis에 플래그가 있으면 전송·on_attempt 없이 LLMQuotaExhausted가 난다."""

    async def scenario() -> None:
        async with redis_store() as (store, _, model):
            await store.set_until(model, datetime.now(UTC) + timedelta(hours=1))
            client, transport = fake_client(model, store, ['{"ok":true}'])
            records: list[LLMAttempt] = []
            with pytest.raises(LLMQuotaExhausted):
                await client.ask_llm("prompt", SCHEMA, on_attempt=records.append)
            transport.generate.assert_not_awaited()
            assert records == []

    asyncio.run(scenario())


def test_flag_set_by_one_client_stops_another() -> None:
    """한 클라이언트(워커)가 받은 하루 한도 429가 Redis를 거쳐 다른 클라이언트의 호출을 막는다."""

    async def scenario() -> None:
        async with redis_store() as (store, client, model):
            first, _ = fake_client(model, store, [per_day_429()])
            with pytest.raises(LLMQuotaExhausted):
                await first.ask_llm("prompt", SCHEMA)
            assert await client.exists(RedisQuotaFlagStore.key(model)) == 1

            other_store = RedisQuotaFlagStore.from_url(REDIS_URL)
            try:
                second, transport = fake_client(model, other_store, ['{"ok":true}'])
                with pytest.raises(LLMQuotaExhausted):
                    await second.ask_llm("prompt", SCHEMA)
                transport.generate.assert_not_awaited()
            finally:
                await other_store.aclose()

    asyncio.run(scenario())
