"""한도 소진 플래그(이슈 #148 1단계). 실제 Gemini와 시계를 쓰지 않는다."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from google.genai import errors

from cloze.config import Settings
from cloze.core.errors import LLMQuotaExhausted
from cloze.infra import gemini
from cloze.infra.gemini import GeminiClient, JSONObject, LLMAttempt, MemoryQuotaFlagStore

pytestmark = pytest.mark.usefixtures("isolated_environment")

SCHEMA: JSONObject = {"type": "object", "required": ["ok"]}
MODEL = Settings().gemini_model
PACIFIC = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemini, "_retry_delay", AsyncMock())
    monkeypatch.setattr(gemini, "_rate_limit_delay", AsyncMock())
    monkeypatch.setattr(gemini, "_jitter", lambda: 0.0)


class Clock:
    """테스트가 옮길 수 있는 고정 시계."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def per_day_429() -> errors.APIError:
    details: list[dict[str, Any]] = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
        }
    ]
    return errors.APIError(429, {"error": {"code": 429, "details": details}})


def make_client(
    responses: list[Any], *, now: datetime = NOW, store: MemoryQuotaFlagStore | None = None
) -> tuple[GeminiClient, MagicMock, Clock, MemoryQuotaFlagStore]:
    transport = MagicMock()
    transport.generate = AsyncMock(side_effect=responses)
    transport.count_tokens = AsyncMock(return_value=7)
    transport.aclose = AsyncMock()
    clock = Clock(now)
    store = store if store is not None else MemoryQuotaFlagStore()
    client = GeminiClient(Settings(), transport=transport, quota_flags=store, clock=clock)
    return client, transport, clock, store


def ask(client: GeminiClient, records: list[LLMAttempt]) -> JSONObject | Exception:
    try:
        return asyncio.run(client.ask_llm("prompt", SCHEMA, on_attempt=records.append))
    except Exception as error:  # noqa: BLE001 - 테스트가 종류를 직접 확인한다.
        return error


def stored_until(store: MemoryQuotaFlagStore) -> datetime | None:
    return asyncio.run(store.get_until(MODEL))


def test_set_flag_skips_transport_and_attempt_record() -> None:
    """플래그가 살아 있으면 전송 계층에 닿지 않고, llm_calls용 on_attempt도 부르지 않는다."""
    store = MemoryQuotaFlagStore()
    asyncio.run(store.set_until(MODEL, NOW + timedelta(hours=1)))
    client, transport, _, _ = make_client(['{"ok":true}'], store=store)
    records: list[LLMAttempt] = []

    result = ask(client, records)

    assert isinstance(result, LLMQuotaExhausted)
    transport.generate.assert_not_awaited()
    assert records == []


def test_daily_429_blocks_the_next_call_until_pacific_midnight() -> None:
    client, transport, _, store = make_client([per_day_429(), '{"ok":true}'])
    records: list[LLMAttempt] = []

    first = ask(client, records)
    second = ask(client, records)

    assert isinstance(first, LLMQuotaExhausted)
    assert isinstance(second, LLMQuotaExhausted)
    assert transport.generate.await_count == 1
    assert [record.outcome for record in records] == ["quota"]
    # 2026-11-29 12:00 PST의 다음 자정은 11-30 00:00 PST(08:00 UTC)다.
    assert stored_until(store) == datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 평상시(PST, UTC-8): 12:00 → 다음 날 00:00 PST.
        (datetime(2026, 11, 29, 20, 0, tzinfo=UTC), datetime(2026, 11, 30, 8, 0, tzinfo=UTC)),
        # 평상시(PDT, UTC-7): 자정 직후 → 거의 하루 뒤 자정.
        (datetime(2026, 7, 1, 7, 30, tzinfo=UTC), datetime(2026, 7, 2, 7, 0, tzinfo=UTC)),
        # 서머타임 시작(2026-03-08, 3월 둘째 일요일) 전날 밤: 자정은 아직 PST.
        (datetime(2026, 3, 8, 4, 0, tzinfo=UTC), datetime(2026, 3, 8, 8, 0, tzinfo=UTC)),
        # 서머타임 시작일 낮: 그날은 23시간이고 다음 자정은 PDT.
        (datetime(2026, 3, 8, 19, 0, tzinfo=UTC), datetime(2026, 3, 9, 7, 0, tzinfo=UTC)),
        # 서머타임 종료(2026-11-01, 11월 첫째 일요일) 전날 낮: 자정은 아직 PDT.
        (datetime(2026, 10, 31, 19, 0, tzinfo=UTC), datetime(2026, 11, 1, 7, 0, tzinfo=UTC)),
        # 서머타임 종료일 낮: 그날은 25시간이고 다음 자정은 PST.
        (datetime(2026, 11, 1, 20, 0, tzinfo=UTC), datetime(2026, 11, 2, 8, 0, tzinfo=UTC)),
        # 정확히 자정이면 그다음 자정까지(이미 초기화된 직후의 429).
        (datetime(2026, 11, 30, 8, 0, tzinfo=UTC), datetime(2026, 12, 1, 8, 0, tzinfo=UTC)),
    ],
)
def test_daily_flag_expires_at_next_pacific_midnight(now: datetime, expected: datetime) -> None:
    assert gemini._next_quota_reset(now) == expected
    local = expected.astimezone(PACIFIC)
    assert (local.hour, local.minute, local.second) == (0, 0, 0)
    assert local.date() == now.astimezone(PACIFIC).date() + timedelta(days=1)

    client, _, _, store = make_client([per_day_429()], now=now)
    assert isinstance(ask(client, []), LLMQuotaExhausted)
    assert stored_until(store) == expected


def test_unknown_429_blocks_briefly_then_calls_again() -> None:
    """모르는 429가 대기 상한까지 계속되면 설정의 짧은 시간(기본 15분)만 막는다."""
    attempts = Settings().gemini_rate_limit_attempts
    client, transport, clock, store = make_client(
        [errors.APIError(429, {})] * attempts + ['{"ok":true}']
    )
    block = timedelta(seconds=Settings().gemini_unknown_quota_block_s)
    assert block == timedelta(minutes=15)

    assert isinstance(ask(client, []), LLMQuotaExhausted)
    assert stored_until(store) == NOW + block
    assert transport.generate.await_count == attempts

    clock.now = NOW + block - timedelta(seconds=1)
    assert isinstance(ask(client, []), LLMQuotaExhausted)
    assert transport.generate.await_count == attempts

    clock.now = NOW + block
    records: list[LLMAttempt] = []
    assert ask(client, records) == {"ok": True}
    assert transport.generate.await_count == attempts + 1
    assert [record.outcome for record in records] == ["ok"]


def test_waiting_request_stops_when_another_client_sets_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A가 모르는 429로 기다리는 동안 B가 하루 한도로 플래그를 세우면 A는 더 보내지 않는다."""
    store = MemoryQuotaFlagStore()
    waiting, waiting_transport, _, _ = make_client(
        [errors.APIError(429, {}), '{"ok":true}'], store=store
    )
    other, other_transport, _, _ = make_client([per_day_429()], store=store)
    set_until = AsyncMock(side_effect=store.set_until)
    monkeypatch.setattr(store, "set_until", set_until)
    other_results: list[Exception] = []

    async def other_sets_flag_while_waiting(_delay: float) -> None:
        try:
            await other.ask_llm("prompt", SCHEMA)
        except LLMQuotaExhausted as error:
            other_results.append(error)

    monkeypatch.setattr(gemini, "_rate_limit_delay", other_sets_flag_while_waiting)
    records: list[LLMAttempt] = []

    result = ask(waiting, records)

    assert isinstance(result, LLMQuotaExhausted)
    assert len(other_results) == 1
    other_transport.generate.assert_awaited_once()
    waiting_transport.generate.assert_awaited_once()
    assert [record.outcome for record in records] == ["transient"]
    # 플래그 때문에 멈춘 A는 플래그를 다시 세우지 않는다. B의 하루 한도 플래그만 남는다.
    set_until.assert_awaited_once()
    assert stored_until(store) == datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


def test_count_tokens_retry_ignores_flag_set_while_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """count_tokens는 재시도 대기 중에 플래그가 서도 막지 않는다."""
    client, transport, _, store = make_client([])
    transport.count_tokens = AsyncMock(side_effect=[errors.APIError(429, {}), 7])

    async def flag_while_waiting(_delay: float) -> None:
        await store.set_until(MODEL, NOW + timedelta(hours=1))

    monkeypatch.setattr(gemini, "_rate_limit_delay", flag_while_waiting)

    assert asyncio.run(client.count_tokens("prompt")) == 7
    assert transport.count_tokens.await_count == 2
    assert stored_until(store) == NOW + timedelta(hours=1)


def test_count_tokens_is_not_blocked_by_flag() -> None:
    store = MemoryQuotaFlagStore()
    asyncio.run(store.set_until(MODEL, NOW + timedelta(hours=1)))
    client, transport, _, _ = make_client([], store=store)
    assert asyncio.run(client.count_tokens("prompt")) == 7
    transport.count_tokens.assert_awaited_once()


def test_injected_store_is_shared_between_clients() -> None:
    store = MemoryQuotaFlagStore()
    first, _, _, _ = make_client([per_day_429()], store=store)
    second, transport, _, _ = make_client(['{"ok":true}'], store=store)
    assert isinstance(ask(first, []), LLMQuotaExhausted)
    assert isinstance(ask(second, []), LLMQuotaExhausted)
    transport.generate.assert_not_awaited()


def test_default_store_is_per_client() -> None:
    """저장소를 주지 않으면 그 클라이언트만 쓰는 메모리 저장소다."""
    transport = MagicMock()
    transport.generate = AsyncMock(side_effect=[per_day_429(), '{"ok":true}'])
    blocked = GeminiClient(Settings(), transport=transport)
    other = GeminiClient(Settings(), transport=transport)
    assert isinstance(ask(blocked, []), LLMQuotaExhausted)
    assert ask(other, []) == {"ok": True}


def test_memory_store_keeps_the_later_expiry() -> None:
    store = MemoryQuotaFlagStore()
    late = NOW + timedelta(hours=10)
    asyncio.run(store.set_until(MODEL, late))
    asyncio.run(store.set_until(MODEL, NOW + timedelta(minutes=15)))
    assert stored_until(store) == late
    assert asyncio.run(store.get_until("other-model")) is None


def test_closed_client_still_reports_closed() -> None:
    store = MemoryQuotaFlagStore()
    asyncio.run(store.set_until(MODEL, NOW + timedelta(hours=1)))
    client, _, _, _ = make_client([], store=store)
    asyncio.run(client.aclose())
    result = ask(client, [])
    assert not isinstance(result, LLMQuotaExhausted)
    assert "closed" in str(result)
