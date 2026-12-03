"""워커의 세트 처리(#52). DB가 필요하다: 로컬에 없으면 건너뛰고 CI에서는 실패시킨다.

가짜 LLM은 시도를 기록한 뒤 형식 오류를 내서, 파이프라인이 규칙 기반 선택으로 넘어가게 한다.
"""

import asyncio
import io
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pypdfium2 as pdfium
import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.config import Settings, load_settings
from cloze.core import pipeline
from cloze.core.errors import LLMInvalidResponse, LLMPermanentError, LLMTransientError
from cloze.core.extract import extract_tokens
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.llm_calls import LLMCallRow
from cloze.infra.db.pages import BlankSetPageRow, PageRow
from cloze.infra.db.users import UserRow
from cloze.infra.gemini import GeminiClient, LLMAttempt, MemoryQuotaFlagStore
from cloze.infra.quota_flags import RedisQuotaFlagStore
from cloze.infra.storage import LocalStorage, source_key
from cloze.worker.run import run_set

type Sessions = async_sessionmaker[AsyncSession]
PDF = (Path(__file__).parent / "fixtures" / "sample.pdf").read_bytes()  # 3쪽


class FakeLLM:
    """n번째 호출(1부터)에서 error(기본은 일시적 오류)를 낸다. 나머지는 형식 오류."""

    def __init__(
        self, transient_at: int | None = None, error: type[Exception] = LLMTransientError
    ) -> None:
        self.calls = 0
        self.transient_at = transient_at
        self.error = error

    async def __call__(self, prompt: str, schema: dict[str, Any], /, **kwargs: Any) -> Any:
        self.calls += 1
        transient = self.calls == self.transient_at
        record = LLMAttempt(self.calls, "transient" if transient else "invalid", 1.0, 1, 1, "m")
        kwargs["on_attempt"](record)
        if transient:
            raise self.error("down")
        raise LLMInvalidResponse("bad")


def _run(test: Callable[[Sessions], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = make_engine(load_settings())
        try:
            await test(make_sessionmaker(engine))
        finally:
            await engine.dispose()

    try:
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")


async def _new_set(
    sessions: Sessions, storage: LocalStorage, pdf: bytes = PDF, **values: Any
) -> uuid.UUID:
    async with sessions() as session:
        user = UserRow(login_id=f"test-{uuid.uuid4().hex[:8]}", password_hash="x", display_name="t")
        session.add(user)
        await session.flush()
        doc_id = uuid.uuid4()
        storage.put(source_key(doc_id), pdf)
        session.add(
            DocumentRow(
                id=doc_id,
                owner_id=user.id,
                sha256=uuid.uuid4().hex,
                filename="t.pdf",
                page_count=3,
                size_bytes=len(pdf),
                source_key=source_key(doc_id),
            )
        )
        await session.flush()
        blank_set = BlankSetRow(
            document_id=doc_id,
            requested_by=user.id,
            idempotency_key="k",
            request_hash="h",
            preset_requested=values.pop("preset", "concept"),
            seed=1,
            progress_total=3,
            **values,
        )
        session.add(blank_set)
        await session.commit()
        return blank_set.id


async def _state(sessions: Sessions, set_id: uuid.UUID) -> tuple[BlankSetRow, int, list[Any]]:
    async with sessions() as session:
        blank_set = await session.get(BlankSetRow, set_id)
        assert blank_set is not None
        pages = await session.scalar(select(func.count()).where(BlankSetPageRow.set_id == set_id))
        calls = (
            await session.execute(
                select(LLMCallRow.kind, LLMCallRow.page_no).where(LLMCallRow.set_id == set_id)
            )
        ).all()
        return blank_set, pages or 0, list(calls)


def test_set_runs_to_done(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage)
        await run_set(set_id, sessions, storage, FakeLLM(), model="m-test")
        blank_set, pages, calls = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.progress_done) == ("done", 3, 3)
        # 직접 고른 방식은 그대로 적용한 방식이다(null은 "분석 전에 끝남"뿐).
        assert (blank_set.preset_applied, blank_set.model) == ("concept", "m-test")
        assert blank_set.prompt_version is not None
        assert blank_set.run_count == 1 and blank_set.finished_at is not None
        assert len(calls) == 6  # 쪽마다 선택 시도 2번(형식 오류 → 1회 재시도)
        async with sessions() as session:
            assert (
                await session.scalar(
                    select(func.count()).where(PageRow.document_id == blank_set.document_id)
                )
                == 3
            )
        assert any(tmp_path.rglob("*.webp"))

    _run(test)


def test_second_set_reuses_saved_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        first = await _new_set(sessions, storage)
        await run_set(first, sessions, storage, FakeLLM())
        async with sessions() as session:
            done = await session.get_one(BlankSetRow, first)
            again = BlankSetRow(
                document_id=done.document_id,
                requested_by=done.requested_by,
                idempotency_key="k2",
                request_hash="h",
                preset_requested="concept",
                seed=2,
                progress_total=3,
            )
            session.add(again)
            await session.commit()

        def no_extract(_: bytes) -> None:
            raise AssertionError("L2: 저장된 토큰이 있으면 다시 추출하지 않는다")

        monkeypatch.setattr(pipeline, "extract_tokens", no_extract)
        await run_set(again.id, sessions, storage, FakeLLM())
        blank_set, pages, _ = await _state(sessions, again.id)
        assert (blank_set.status, pages) == ("done", 3)

    _run(test)


@pytest.mark.parametrize("broken", ["corrupt", "missing", "partial"])
def test_broken_saved_tokens_fall_back_to_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """저장본이 깨졌거나 없거나 일부만 있으면 처음부터 추출해 끝까지 만든다."""

    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        first = await _new_set(sessions, storage)
        await run_set(first, sessions, storage, FakeLLM())
        async with sessions() as session:
            done = await session.get_one(BlankSetRow, first)
            rows = list(
                await session.scalars(
                    select(PageRow)
                    .where(PageRow.document_id == done.document_id)
                    .order_by(PageRow.page_no)
                )
            )
            if broken == "corrupt":  # PageTokens 모양이 바뀐 경우와 같다
                storage.put(rows[0].tokens_key, b'{"page": 1}')
            elif broken == "missing":
                (tmp_path / rows[1].tokens_key).unlink()
            else:
                await session.delete(rows[2])
            again = BlankSetRow(
                document_id=done.document_id,
                requested_by=done.requested_by,
                idempotency_key="k2",
                request_hash="h",
                preset_requested="concept",
                seed=2,
                progress_total=3,
            )
            session.add(again)
            await session.commit()

        extracted = 0
        original = extract_tokens

        def counting(pdf: bytes) -> Any:
            nonlocal extracted
            extracted += 1
            return original(pdf)

        monkeypatch.setattr(pipeline, "extract_tokens", counting)
        await run_set(again.id, sessions, storage, FakeLLM())
        blank_set, pages, _ = await _state(sessions, again.id)
        assert (blank_set.status, pages, extracted) == ("done", 3, 1)

    _run(test)


def test_rerun_after_transient_error_skips_finished_pages(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage)
        with pytest.raises(LLMTransientError):  # 2쪽 첫 호출에서 끊김 → 미들웨어가 다시 실행
            await run_set(set_id, sessions, storage, FakeLLM(transient_at=3))
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages) == ("running", 1)

        await run_set(set_id, sessions, storage, FakeLLM())
        blank_set, pages, calls = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.run_count) == ("done", 3, 2)
        # 1쪽은 첫 실행의 2번뿐이다. 재실행에서 Gemini를 다시 부르지 않았다.
        assert [page for _, page in calls].count(1) == 2

    _run(test)


def test_auto_analysis_is_saved_and_not_repeated(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage, preset="auto")
        with pytest.raises(LLMTransientError):  # 분석 1번 + 1쪽 2번 뒤 2쪽에서 끊김
            await run_set(set_id, sessions, storage, FakeLLM(transient_at=4))
        await run_set(set_id, sessions, storage, FakeLLM())
        blank_set, _, calls = await _state(sessions, set_id)
        assert blank_set.status == "done" and blank_set.preset_applied == "concept"
        assert blank_set.analysis is not None
        assert [kind for kind, _ in calls].count("analyze") == 1

    _run(test)


def test_run_limit_ends_set(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        exhausted = await _new_set(sessions, storage, run_count=4)
        await run_set(exhausted, sessions, storage, FakeLLM())
        blank_set, pages, _ = await _state(sessions, exhausted)
        assert (blank_set.status, blank_set.error_code, pages) == (
            "failed",
            "processing_failed",
            0,
        )

        last_try = await _new_set(sessions, storage, run_count=3)
        await run_set(last_try, sessions, storage, FakeLLM(transient_at=3))  # 던지지 않는다
        blank_set, pages, _ = await _state(sessions, last_try)
        assert (blank_set.status, blank_set.error_code, pages) == ("partial", None, 1)

        # 일시적 오류가 아닌 예외도 같다: 상한 전이면 던지고, 마지막 실행이면 partial로 끝낸다.
        broken = await _new_set(sessions, storage)
        with pytest.raises(RuntimeError):
            await run_set(broken, sessions, storage, FakeLLM(transient_at=3, error=RuntimeError))
        last_broken = await _new_set(sessions, storage, run_count=3)
        await run_set(last_broken, sessions, storage, FakeLLM(transient_at=3, error=RuntimeError))
        blank_set, pages, _ = await _state(sessions, last_broken)
        assert (blank_set.status, pages) == ("partial", 1)

    _run(test)


def test_finished_deleted_and_unreadable_sets(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        done = await _new_set(sessions, storage, status="done")
        await run_set(done, sessions, storage, FakeLLM())
        blank_set, _, _ = await _state(sessions, done)
        assert (blank_set.status, blank_set.run_count) == ("done", 0)  # 손대지 않음

        deleted = await _new_set(sessions, storage)
        async with sessions() as session:
            row = await session.get(BlankSetRow, deleted)
            assert row is not None
            document = await session.get(DocumentRow, row.document_id)
            assert document is not None
            document.deleted_at = datetime.now(UTC)
            await session.commit()
        await run_set(deleted, sessions, storage, FakeLLM())
        blank_set, pages, _ = await _state(sessions, deleted)
        assert (blank_set.status, blank_set.error_code, pages) == ("failed", "document_deleted", 0)

        # 원본이 없으면 다시 해도 같으니 상한까지 돌지 않고 바로 끝낸다.
        missing = await _new_set(sessions, storage)
        async with sessions() as session:
            row = await session.get(BlankSetRow, missing)
            assert row is not None
            (tmp_path / source_key(row.document_id)).unlink()
        await run_set(missing, sessions, storage, FakeLLM())
        blank_set, _, _ = await _state(sessions, missing)
        assert (blank_set.status, blank_set.error_code, blank_set.run_count) == (
            "failed",
            "processing_failed",
            1,
        )

        blank = pdfium.PdfDocument.new()
        blank.new_page(100, 100)
        buffer = io.BytesIO()
        blank.save(buffer)
        unreadable = await _new_set(sessions, storage, pdf=buffer.getvalue())
        await run_set(unreadable, sessions, storage, FakeLLM())
        blank_set, _, _ = await _state(sessions, unreadable)
        assert (blank_set.status, blank_set.error_code) == ("failed", "unreadable_pdf")

    _run(test)


def test_missing_gemini_key_still_finishes_with_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """키가 없으면 첫 요청이 영구 오류라 규칙 기반으로 끝까지 만든다(멈추지 않는다)."""
    import cloze.worker as worker

    settings = worker._settings.model_copy(update={"gemini_api_key": None, "storage_dir": tmp_path})
    monkeypatch.setattr(worker, "_settings", settings)

    async def test(sessions: Sessions) -> None:
        set_id = await _new_set(sessions, LocalStorage(tmp_path))
        await worker.process_set(str(set_id))
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages) == ("done", 3)

    _run(test)


class GateLLM:
    """재배달로 겹친 실행을 흉내 낸다. 첫 호출에서 reached를 알리고 gate가 열릴 때까지 기다린다.

    분석 요청에는 preset을 답하고, 선택 요청은 형식 오류(규칙 기반으로 넘어감)나 error를 낸다.
    """

    def __init__(self, preset: str = "concept", error: type[Exception] | None = None) -> None:
        self.preset = preset
        self.error = error
        self.reached = asyncio.Event()
        self.gate = asyncio.Event()

    async def __call__(self, prompt: str, schema: dict[str, Any], /, **kwargs: Any) -> Any:
        kwargs["on_attempt"](LLMAttempt(1, "invalid", 1.0, 1, 1, "m"))
        if not self.reached.is_set():
            self.reached.set()
            await self.gate.wait()
        if "preset" in schema.get("properties", {}):
            return {"doc_type": "기타", "preset": self.preset, "reason": "r"}
        if self.error:
            raise self.error("down")
        raise LLMInvalidResponse("bad")


def test_overlapping_run_keeps_first_saved_analysis(tmp_path: Path) -> None:
    """늦게 분석을 끝낸 실행이 저장된 분석을 덮어써 쪽마다 방식이 섞이지 않는다(3절 7번)."""

    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage, preset="auto")
        slow = GateLLM("vocab")
        first = asyncio.create_task(run_set(set_id, sessions, storage, slow))
        await slow.reached.wait()  # 첫 실행이 분석 중일 때 재배달된 실행이 끝까지 돈다
        fast = GateLLM("number")
        fast.gate.set()
        await run_set(set_id, sessions, storage, fast)
        slow.gate.set()
        await first
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages) == ("done", 3)
        assert blank_set.analysis is not None and blank_set.analysis["preset"] == "number"
        assert blank_set.preset_applied == "number"

    _run(test)


def test_overlapping_last_run_does_not_reopen_finished_set(tmp_path: Path) -> None:
    """다른 실행이 done으로 끝낸 세트를 겹쳐 돌던 마지막 실행이 partial로 덮어쓰지 않는다."""

    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage, run_count=2)
        third = GateLLM()
        first = asyncio.create_task(run_set(set_id, sessions, storage, third))  # run_count 3
        await third.reached.wait()
        last = GateLLM(error=LLMTransientError)
        second = asyncio.create_task(run_set(set_id, sessions, storage, last))  # run_count 4
        await last.reached.wait()
        third.gate.set()
        await first
        finished = (await _state(sessions, set_id))[0].finished_at
        last.gate.set()
        await second  # 마지막 실행이라 던지지 않는다
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.finished_at) == ("done", 3, finished)

    _run(test)


def test_bad_set_id_is_dropped_without_retry() -> None:
    import cloze.worker as worker

    # 던지면 재시도 미들웨어가 같은 실패를 5번 더 돌린다. DB에 닿기 전에 끝난다.
    asyncio.run(worker.process_set("not-a-uuid"))


# --- Gemini를 그만 부른 이유(#148) ---

FAR_FUTURE = datetime(2999, 1, 1, tzinfo=UTC)


async def _flagged_client() -> tuple[GeminiClient, MagicMock]:
    """하루 한도 플래그가 서 있는 실제 GeminiClient. 전송은 가짜라 불리면 횟수가 남는다."""
    flags = MemoryQuotaFlagStore()
    settings = Settings()
    await flags.set_until(settings.gemini_model, FAR_FUTURE)
    transport = MagicMock()
    transport.generate = AsyncMock(side_effect=AssertionError("Gemini를 부르면 안 된다"))
    return GeminiClient(settings, transport=transport, quota_flags=flags), transport


def test_quota_flag_finishes_set_without_gemini_and_saves_llm_quota(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage)
        client, transport = await _flagged_client()
        await run_set(set_id, sessions, storage, client.ask_llm)
        blank_set, pages, calls = await _state(sessions, set_id)
        assert (blank_set.status, pages) == ("done", 3)
        assert blank_set.fallback_reason == "llm_quota"
        assert transport.generate.await_count == 0
        assert calls == []  # 전송하지 않은 호출은 llm_calls에 없다

    _run(test)


def test_permanent_error_saves_llm_unavailable(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage)
        llm = FakeLLM(transient_at=1, error=LLMPermanentError)
        await run_set(set_id, sessions, storage, llm)
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages) == ("done", 3)
        assert blank_set.fallback_reason == "llm_unavailable"
        assert llm.calls == 1  # 영구 오류 뒤로는 부르지 않는다

    _run(test)


def test_working_gemini_leaves_fallback_reason_null(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        set_id = await _new_set(sessions, storage)
        # 형식 오류는 그 쪽만 규칙 기반으로 넘기고 Gemini를 그만 부르지는 않는다.
        await run_set(set_id, sessions, storage, FakeLLM())
        blank_set, _, calls = await _state(sessions, set_id)
        assert blank_set.status == "done" and len(calls) == 6
        assert blank_set.fallback_reason is None

    _run(test)


class PageTwoFailsOnce(LocalStorage):
    """2쪽의 가린 이미지를 처음 저장할 때 한 번 실패한다. 1쪽만 저장하고 끊긴 실행을 흉내 낸다."""

    failed = False

    def put(self, key: str, data: bytes) -> None:
        if "/blank_sets/" in key and key.endswith("/2.webp") and not self.failed:
            self.failed = True
            raise OSError("disk")
        super().put(key, data)


def test_rerun_keeps_first_fallback_reason(tmp_path: Path) -> None:
    """앞 실행이 정한 이유를 재실행이 지우거나 바꾸지 않는다(#148 결정: 처음 값 유지)."""

    async def test(sessions: Sessions) -> None:
        storage = PageTwoFailsOnce(tmp_path)
        # 1회차: 1쪽 선택에서 영구 오류 → 1쪽을 규칙 기반으로 저장하고 2쪽 저장에서 끊긴다.
        set_id = await _new_set(sessions, storage)
        llm = FakeLLM(transient_at=1, error=LLMPermanentError)
        with pytest.raises(OSError, match="disk"):
            await run_set(set_id, sessions, storage, llm)
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.fallback_reason) == (
            "running",
            1,
            "llm_unavailable",
        )
        # 2회차: 하루 한도 플래그가 서 있어 남은 쪽은 llm_quota로 만들어진다.
        client, _ = await _flagged_client()
        await run_set(set_id, sessions, storage, client.ask_llm)
        blank_set, pages, _ = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.run_count) == ("done", 3, 2)
        assert blank_set.fallback_reason == "llm_unavailable"

    _run(test)


# --- 워커의 Redis 한도 플래그(#148) ---


class FlaggedStore:
    """하루 한도 플래그가 서 있는 저장소. 워커가 닫았는지 기록한다."""

    def __init__(self) -> None:
        self.closed = False

    async def get_until(self, key: str) -> datetime | None:
        return FAR_FUTURE

    async def set_until(self, key: str, until: datetime) -> None:
        raise AssertionError("플래그가 서 있으면 Gemini를 부르지 않으니 다시 세울 일이 없다")

    async def aclose(self) -> None:
        self.closed = True


def _worker_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **values: Any) -> Settings:
    import cloze.worker as worker

    # 키를 지워 둔다. 플래그를 보지 못하면 전송 대신 영구 오류(llm_unavailable)로 끝나 구별된다.
    update = {"gemini_api_key": None, "storage_dir": tmp_path, **values}
    settings = worker._settings.model_copy(update=update)
    monkeypatch.setattr(worker, "_settings", settings)
    return settings


def test_worker_passes_redis_flag_store_to_gemini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cloze.worker as worker

    settings = _worker_settings(monkeypatch, tmp_path)
    store = FlaggedStore()
    urls: list[str] = []

    def from_url(url: str, **kwargs: Any) -> FlaggedStore:
        urls.append(url)
        return store

    monkeypatch.setattr(RedisQuotaFlagStore, "from_url", from_url)

    async def test(sessions: Sessions) -> None:
        set_id = await _new_set(sessions, LocalStorage(tmp_path))
        await worker.process_set(str(set_id))
        blank_set, pages, calls = await _state(sessions, set_id)
        assert (blank_set.status, pages, blank_set.fallback_reason) == ("done", 3, "llm_quota")
        assert calls == []
        assert urls == [settings.redis_url]
        assert store.closed

    _run(test)


def test_worker_disposes_engine_when_flag_store_cannot_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """잘못된 CLOZE_REDIS_URL로 저장소를 못 만들어도 엔진은 닫는다."""
    import cloze.infra.db as db
    import cloze.worker as worker

    _worker_settings(monkeypatch, tmp_path, redis_url="not-a-redis-url")
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(db, "make_engine", lambda settings: engine)

    with pytest.raises(ValueError):
        asyncio.run(worker.process_set(str(uuid.uuid4())))
    engine.dispose.assert_awaited_once()


def test_flag_in_redis_stops_gemini_for_next_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """앞 세트(다른 클라이언트)가 Redis에 세운 하루 한도 플래그를 다음 세트의 워커가 본다."""
    import cloze.worker as worker

    model = f"test-{uuid.uuid4().hex}"
    settings = _worker_settings(monkeypatch, tmp_path, gemini_model=model)

    async def test(sessions: Sessions) -> None:
        redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2)
        try:
            await redis.ping()
        except (RedisError, OSError):
            await redis.aclose()
            if os.environ.get("CI"):
                raise
            pytest.skip("로컬 Redis가 없다: docker compose up -d redis")
        writer = RedisQuotaFlagStore(redis)
        try:
            await writer.set_until(model, FAR_FUTURE)
            set_id = await _new_set(sessions, LocalStorage(tmp_path))
            await worker.process_set(str(set_id))
            blank_set, pages, calls = await _state(sessions, set_id)
            assert (blank_set.status, pages) == ("done", 3)
            assert blank_set.fallback_reason == "llm_quota"
            assert calls == []  # Gemini 호출 0회
        finally:
            await redis.delete(RedisQuotaFlagStore.key(model))
            await writer.aclose()

    _run(test)
