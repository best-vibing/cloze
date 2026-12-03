"""scripts/rehearsal_metrics(#61) 확인. 로컬에 DB가 없으면 건너뛰고, CI에서는 실패시킨다.

다른 테스트의 행과 섞이지 않게 먼 미래(2100년)에 만든 세트로 잰다.
"""

import asyncio
import importlib.util
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, update
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.config import load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.llm_calls import LLMCallRow
from cloze.infra.db.pages import BlankSetPageRow

# scripts/는 패키지가 아니고 pytest가 레포 루트를 sys.path에 넣지 않아 파일 경로로 불러온다.
_SCRIPT = Path(__file__).parents[1] / "scripts" / "rehearsal_metrics.py"
_spec = importlib.util.spec_from_file_location("rehearsal_metrics", _SCRIPT)
assert _spec is not None and _spec.loader is not None
metrics = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(metrics)

type Sessions = async_sessionmaker[AsyncSession]
type InsertSet = Callable[..., Awaitable[uuid.UUID]]
type DeleteSet = Callable[[AsyncSession, uuid.UUID], Awaitable[None]]

T0 = datetime(2100, 1, 1, tzinfo=UTC)
# (selection_source, attempts): Gemini 첫 시도 통과, 재시도 뒤 통과, 두 번 탈락해 규칙, 글자 없음
PAGES = [("gemini", 1), ("gemini", 2), ("rule", 2), ("none", 0)]
# (kind, page_no, outcome): 위 쪽들에 맞는 호출. 2쪽은 형식 오류 뒤 통과, 3쪽은 두 번 답했지만 탈락
CALLS: list[tuple[str, int | None, str]] = [
    ("analyze", None, "ok"),
    ("select", 1, "ok"),
    ("select", 2, "invalid"),
    ("select", 2, "ok"),
    ("select", 3, "ok"),
    ("select", 3, "ok"),
]
# 하루 한도에 걸린 세트: 1쪽은 호출 전에 attempts가 1로 올랐지만 Gemini는 답하지 않았다.
QUOTA_PAGES = [("rule", 1)]
QUOTA_CALLS: list[tuple[str, int | None, str]] = [("analyze", None, "ok"), ("select", 1, "quota")]


def _run(test: Callable[[Sessions], Awaitable[None]]) -> None:
    async def main_() -> None:
        engine = make_engine(load_settings())
        try:
            await test(make_sessionmaker(engine))
        finally:
            await engine.dispose()

    try:
        asyncio.run(main_(), loop_factory=asyncio.SelectorEventLoop)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")


async def _make_set(
    session: AsyncSession,
    insert: InsertSet,
    minutes: int,
    secs: int,
    pages: list[tuple[str, int]] = PAGES,
    calls: list[tuple[str, int | None, str]] = CALLS,
    fallback_reason: str | None = None,
) -> uuid.UUID:
    set_id = await insert(session, key=f"metrics-{uuid.uuid4().hex[:8]}")
    created = T0 + timedelta(minutes=minutes)
    await session.execute(
        update(BlankSetRow)
        .where(BlankSetRow.id == set_id)
        .values(
            created_at=created,
            finished_at=created + timedelta(seconds=secs),
            status="done",
            progress_total=10,
            fallback_reason=fallback_reason,
        )
    )
    for page_no, (source, attempts) in enumerate(pages, start=1):
        session.add(
            BlankSetPageRow(
                set_id=set_id,
                page_no=page_no,
                image_key=f"{set_id}/{page_no}",
                selection_source=source,
                quality={"survival_ratio": 1.0, "attempts": attempts},
            )
        )
    for kind, call_page, outcome in calls:
        session.add(
            LLMCallRow(
                set_id=set_id,
                page_no=call_page,
                kind=kind,
                attempt=1,
                model="m",
                outcome=outcome,
                latency_ms=1.0,
                created_at=created,
            )
        )
    await session.flush()
    return set_id


def test_collects_three_measurements(
    insert_blank_set: InsertSet, delete_blank_set: DeleteSet
) -> None:
    async def test(sessions: Sessions) -> None:
        async with sessions() as session:
            ids = [
                await _make_set(session, insert_blank_set, minutes, secs)
                for minutes, secs in ((0, 4), (1, 8), (2, 12))
            ]
            # Gemini가 답하지 못한 쪽은 게이트 통과율의 분모에서 빠진다.
            ids.append(
                await _make_set(
                    session,
                    insert_blank_set,
                    3,
                    8,
                    QUOTA_PAGES,
                    QUOTA_CALLS,
                    fallback_reason="llm_quota",
                )
            )
            # 기간 밖의 세트는 세지 않는다.
            ids.append(await _make_set(session, insert_blank_set, 60 * 24, 100))
            await session.commit()
        try:
            async with sessions() as session:
                conn = await session.connection()
                data = await metrics.collect(conn, T0, T0 + timedelta(hours=1))
                with pytest.raises(DBAPIError, match="read-only"):
                    await conn.exec_driver_sql("DELETE FROM llm_calls WHERE false")
                await session.rollback()
        finally:
            async with sessions() as session:
                for set_id in ids:
                    await session.execute(delete(LLMCallRow).where(LLMCallRow.set_id == set_id))
                    await session.execute(
                        delete(BlankSetPageRow).where(BlankSetPageRow.set_id == set_id)
                    )
                    await delete_blank_set(session, set_id)
        time, gate, calls = data["time"], data["gate"], data["calls"]
        assert (time["sets"], time["p50"], time["max"]) == (4, 8.0, 12.0)
        assert dict(gate) == {
            "pages": 13,
            "tried": 9,
            "passed": 6,
            "passed_first": 3,
            "n_rule": 4,
            "n_none": 3,
        }
        assert (calls["sets"], calls["calls"]) == (4, 20)
        assert (calls["n_analyze"], calls["n_select"]) == (4, 16)
        assert (calls["ok"], calls["not_ok"], calls["quota"]) == (16, 4, 1)
        assert calls["quota_sets"] == 1
        table = metrics.render(data)
        assert "| 품질 게이트 통과율(Gemini) | 66.7% (6/9) | 첫 시도 통과 3쪽 |" in table
        assert "| Gemini 호출 수 | 20회 | 세트 4개, 세트당 5.0회 |" in table

    _run(test)


def test_render_without_sets() -> None:
    empty = {"sets": 0, "p50": None, "p95": None, "max": None}
    gate = dict.fromkeys(("pages", "tried", "passed", "passed_first", "n_rule", "n_none"), 0)
    calls = dict.fromkeys(("sets", "calls", "n_analyze", "n_select", "ok", "not_ok", "quota"), 0)
    table = metrics.render({"time": empty, "gate": gate, "calls": {**calls, "quota_sets": 0}})
    assert "| 10쪽 처리 시간 P50 / P95 / 최대 | - / - / - |" in table
    assert "| 품질 게이트 통과율(Gemini) | - |" in table


def test_since_needs_timezone(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        metrics.main(["--since", "2026-12-08T14:00"])
    assert "시간대" in capsys.readouterr().err
