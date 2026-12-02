"""멈춘 세트 다시 등록 명령(#52). DB가 필요하다: 로컬에 없으면 건너뛰고 CI에서는 실패시킨다."""

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.config import load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.users import UserRow
from cloze.worker.requeue import RequeueFailed, _main, requeue

type Sessions = async_sessionmaker[AsyncSession]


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


async def _sets(sessions: Sessions, *states: tuple[str, int]) -> list[uuid.UUID]:
    """(상태, 몇 분 전에 마지막으로 진행했나)마다 세트를 하나씩 만든다."""
    async with sessions() as session:
        user = UserRow(login_id=f"test-{uuid.uuid4().hex[:8]}", password_hash="x", display_name="t")
        session.add(user)
        await session.flush()
        document = DocumentRow(
            owner_id=user.id,
            sha256=uuid.uuid4().hex,
            filename="t.pdf",
            page_count=1,
            size_bytes=1,
            source_key="x",
        )
        session.add(document)
        await session.flush()  # relationship이 없어 넣는 순서를 정해 준다
        rows = [
            BlankSetRow(
                document_id=document.id,
                requested_by=user.id,
                idempotency_key=uuid.uuid4().hex,
                request_hash="h",
                preset_requested="concept",
                seed=1,
                progress_total=1,
                status=status,
            )
            for status, _ in states
        ]
        session.add_all(rows)
        await session.flush()
        now = datetime.now(UTC)
        for row, (_, minutes) in zip(rows, states, strict=True):
            await session.execute(
                update(BlankSetRow)
                .where(BlankSetRow.id == row.id)
                .values(updated_at=now - timedelta(minutes=minutes))
            )
        await session.commit()
        return [row.id for row in rows]


def _recorder() -> tuple[list[uuid.UUID], Any]:
    enqueued: list[uuid.UUID] = []

    async def enqueue(set_id: uuid.UUID) -> None:
        enqueued.append(set_id)

    return enqueued, enqueue


def test_older_than_requeues_stuck_sets_once() -> None:
    async def test(sessions: Sessions) -> None:
        stuck, waiting, fresh, done = await _sets(
            sessions, ("running", 60), ("queued", 60), ("running", 1), ("done", 60)
        )
        enqueued, enqueue = _recorder()
        claimed = await requeue(sessions, enqueue, older_than=timedelta(minutes=10))
        assert {stuck, waiting} <= set(claimed) and not {fresh, done} & set(claimed)
        assert enqueued == claimed

        # 고르면서 updated_at을 지금으로 바꾸므로, 곧바로 다시 돌려도 또 등록하지 않는다.
        again = await requeue(sessions, enqueue, older_than=timedelta(minutes=10))
        assert not {stuck, waiting} & set(again)

    _run(test)


def test_set_ids_skip_finished_sets() -> None:
    async def test(sessions: Sessions) -> None:
        running, done = await _sets(sessions, ("running", 1), ("done", 1))
        enqueued, enqueue = _recorder()
        assert await requeue(sessions, enqueue, set_ids=[running, done]) == [running]
        assert enqueued == [running]

    _run(test)


def test_requeue_needs_a_target() -> None:
    with pytest.raises(ValueError):
        asyncio.run(requeue(None, None))  # type: ignore[arg-type]


def test_enqueue_failure_reports_sets_left() -> None:
    """등록이 중간에 실패하면 선점만 되고 큐에 못 들어간 세트를 알려 준다(숨겨지지 않게)."""

    async def test(sessions: Sessions) -> None:
        ids = await _sets(sessions, ("running", 60), ("running", 60), ("running", 60))
        enqueued: list[uuid.UUID] = []

        async def flaky(set_id: uuid.UUID) -> None:
            if enqueued:
                raise ConnectionError("redis down")
            enqueued.append(set_id)

        with pytest.raises(RequeueFailed) as failed:
            await requeue(sessions, flaky, set_ids=ids)
        assert failed.value.done == enqueued and len(failed.value.left) == 2
        assert set(failed.value.done) | set(failed.value.left) == set(ids)

    _run(test)


@pytest.mark.parametrize("minutes", ["0", "-5"])
def test_older_than_must_be_positive(minutes: str) -> None:
    # 0 이하면 지금 처리 중인 세트까지 전부 다시 등록한다. DB에 닿기 전에 막는다.
    with pytest.raises(SystemExit):
        asyncio.run(_main(["--older-than", minutes]))
