"""Taskiq 브로커와 작업.

워커: uv run taskiq worker cloze.worker:broker --workers 1 --max-async-tasks 1
--workers를 빼면 taskiq 기본값 2개가 뜬다(신뢰성 설계 5절의 워커 수와 Gemini 동시 상한이 어긋남).
스케줄러(반드시 한 개, ADR-011): uv run taskiq scheduler cloze.worker:scheduler
"""

import logging
import uuid
from datetime import UTC, datetime

from taskiq import SimpleRetryMiddleware, TaskiqScheduler
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from cloze.config import load_settings

logger = logging.getLogger(__name__)
_settings = load_settings()

# 회수 잠금(XAUTOCLAIM)을 잡은 채 워커가 강제 종료돼도 이 시간 뒤에는 풀린다.
# 기본값 None이면 풀리지 않아 다른 워커가 모두 잠금을 기다리며 멈춘다.
AUTOCLAIM_LOCK_TIMEOUT_S = 30

# ADR-001: ack를 지원하는 Stream 브로커만 쓴다. ack는 기본값(when_saved)대로 실행이 끝난 뒤 보낸다.
# 재시도 횟수는 run_count 상한(4)보다 크게 둬서 판단을 DB 쪽이 하게 한다(신뢰성 설계 3절).
#
# 한 번에 하나만 가져온다(xread_count·unacknowledged_batch_size = 1). 기본값 100이면
# --max-async-tasks 1이어도 쌓인 작업을 한꺼번에 이 컨슈머의 대기 목록(PEL)으로 가져와,
# 시작도 안 한 작업의 idle 시계가 그때부터 간다. 8분짜리 3개면 세 번째는 15분을 넘겨
# 다른 워커가 회수하고, 원래 워커도 실행해 두 번 돈다(신뢰성 설계 2절, #91 리뷰).
broker = RedisStreamBroker(
    _settings.redis_url,
    idle_timeout=_settings.queue_idle_timeout_ms,
    xread_count=1,
    unacknowledged_batch_size=1,
    unacknowledged_lock_timeout=AUTOCLAIM_LOCK_TIMEOUT_S,
).with_middlewares(SimpleRetryMiddleware(default_retry_count=5))


# 이름을 고정한다. 기본 이름은 모듈 경로라 파일을 옮기면 바뀌고, 큐에 남은 옛 이름의 작업은
# 워커가 모르는 작업으로 ack되어 사라진다(재배달 실험에서 확인).
@broker.task(task_name="process_set", timeout=_settings.task_timeout_s, retry_on_error=True)
async def process_set(set_id: str) -> None:
    # 세트 ID는 UUID 문자열이다(ADR-006). 연결·클라이언트는 작업마다 만들고 닫는다.
    # 프로세스당 작업이 하나씩이라(--max-async-tasks 1) 만드는 비용보다 단순함이 낫다.
    from cloze.infra.db import make_engine, make_sessionmaker
    from cloze.infra.gemini import GeminiClient
    from cloze.infra.quota_flags import RedisQuotaFlagStore
    from cloze.infra.storage import LocalStorage
    from cloze.worker.run import run_set

    logger.info("세트 %s 받음", set_id)
    try:
        parsed = uuid.UUID(set_id)
    except ValueError:  # 다시 해도 같다. 던지면 재시도 미들웨어가 5번 더 돌린다.
        logger.error("세트 ID가 UUID가 아니다: %r", set_id)
        return
    engine = make_engine(_settings)
    quota_flags: RedisQuotaFlagStore | None = None
    try:
        # 한도 플래그는 Redis에 둔다. 세트마다 클라이언트를 새로 만들어도, 다른 워커 프로세스여도
        # 앞 세트가 세운 하루 한도 플래그를 보고 Gemini를 부르지 않는다(#148). Redis가 멈추면
        # 플래그가 없는 것으로 보고 Gemini를 부른다(fail-open, 연결은 첫 호출 때 맺는다).
        # 잘못된 CLOZE_REDIS_URL처럼 여기서 실패해도 엔진은 닫는다.
        quota_flags = RedisQuotaFlagStore.from_url(_settings.redis_url)
        client = GeminiClient(_settings, quota_flags=quota_flags)  # 실패해도 엔진은 닫는다
        try:
            await run_set(
                parsed,
                make_sessionmaker(engine),
                LocalStorage(_settings.storage_dir),
                client.ask_llm,
                model=_settings.gemini_model,
            )
        finally:
            await client.aclose()
    finally:
        try:
            if quota_flags is not None:
                await quota_flags.aclose()  # 예외를 올리지 않는다
        finally:
            await engine.dispose()
    logger.info("세트 %s 끝", set_id)


# 스케줄러는 쪽지만 넣고 실행은 워커가 한다. 매시 정각(ADR-011, 주기 [가설]).
# 재시도하지 않는다: 실패해도 다음 실행이 DB 전체를 다시 훑는다.
@broker.task(task_name="cleanup", schedule=[{"cron": "0 * * * *"}])
async def cleanup() -> None:
    from cloze.infra.db import make_engine, make_sessionmaker
    from cloze.infra.storage import LocalStorage
    from cloze.worker.cleanup import cleanup as run_cleanup

    async def enqueue(set_id: uuid.UUID) -> None:
        await process_set.kiq(str(set_id))

    engine = make_engine(_settings)
    try:
        storage = LocalStorage(_settings.storage_dir)
        await run_cleanup(make_sessionmaker(engine), storage, enqueue, datetime.now(UTC))
    finally:
        await engine.dispose()


scheduler = TaskiqScheduler(broker, sources=[LabelScheduleSource(broker)])
