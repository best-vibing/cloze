"""정리 작업(#30). 파일 훑기는 DB 없이, 나머지는 DB가 필요하다(로컬에 없으면 건너뜀)."""

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.config import load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import BlankRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.llm_calls import LLMCallRow
from cloze.infra.db.pages import BlankSetPageRow, PageRow
from cloze.infra.db.users import UserRow
from cloze.infra.storage import LocalStorage, page_keys, redacted_key, source_key
from cloze.worker.cleanup import (
    GRACE,
    QUEUED_STUCK_AFTER,
    STUCK_AFTER,
    _purge_document,
    cleanup,
    orphan_paths,
)

type Sessions = async_sessionmaker[AsyncSession]
OLD = 3 * 3600.0  # 유예(1시간)보다 오래된 파일의 나이(초)


def _age(path: Path, seconds: float, now: float) -> None:
    for p in [path, *path.rglob("*")]:
        os.utime(p, (now - seconds, now - seconds))


def test_orphan_paths_keeps_known_and_recent(tmp_path: Path) -> None:
    now = 1_000_000_000.0
    known_doc, known_set = uuid.uuid4(), uuid.uuid4()
    storage = LocalStorage(tmp_path)
    old_orphan, new_orphan, gone_set = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    storage.put(source_key(known_doc), b"pdf")
    storage.put(redacted_key(known_doc, known_set, 1), b"img")
    storage.put(redacted_key(known_doc, gone_set, 1), b"img")
    storage.put(f"documents/{known_doc}/pages/v1/.1.json.abcd.tmp", b"half")
    storage.put(source_key(old_orphan), b"pdf")
    storage.put(source_key(new_orphan), b"pdf")
    _age(tmp_path / "documents", OLD, now)
    _age(tmp_path / "documents" / str(new_orphan), 60, now)  # 막 저장한 파일

    found = orphan_paths(tmp_path, {known_doc}, {known_set}, now - GRACE.total_seconds())

    docs = tmp_path / "documents"
    assert set(found) == {
        docs / str(old_orphan),
        docs / str(known_doc) / "blank_sets" / str(gone_set),
        docs / str(known_doc) / "pages" / "v1" / ".1.json.abcd.tmp",
    }
    assert orphan_paths(tmp_path / "empty", set(), set(), now) == []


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


async def _document(
    sessions: Sessions, storage: LocalStorage, *, deleted: timedelta | None, sets: list[str]
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """문서 하나와 sets 상태의 세트들. 세트마다 쪽·빈칸·LLM 기록·파일을 하나씩 붙인다."""
    now = datetime.now(UTC)
    async with sessions() as session:
        user = UserRow(login_id=f"test-{uuid.uuid4().hex[:8]}", password_hash="x", display_name="t")
        session.add(user)
        await session.flush()
        doc_id = uuid.uuid4()
        storage.put(source_key(doc_id), b"pdf")
        image_key, tokens_key = page_keys(doc_id, 1, 1)
        storage.put(image_key, b"img")
        session.add(
            DocumentRow(
                id=doc_id,
                owner_id=user.id,
                sha256=uuid.uuid4().hex,
                filename="t.pdf",
                page_count=1,
                size_bytes=3,
                source_key=source_key(doc_id),
                created_at=now - 2 * GRACE,
                deleted_at=None if deleted is None else now - deleted,
            )
        )
        # relationship이 없어 넣는 순서를 SQLAlchemy가 모른다. 문서를 먼저 넣는다.
        await session.flush()
        session.add(
            PageRow(
                document_id=doc_id,
                page_no=1,
                extract_version=1,
                width_pt=1,
                height_pt=1,
                source="text",
                image_key=image_key,
                tokens_key=tokens_key,
            )
        )
        set_ids = []
        for status in sets:
            blank_set = BlankSetRow(
                document_id=doc_id,
                requested_by=user.id,
                idempotency_key=uuid.uuid4().hex,
                request_hash="h",
                preset_requested="concept",
                seed=1,
                progress_total=1,
                status=status,
            )
            session.add(blank_set)
            await session.flush()
            set_ids.append(blank_set.id)
            redacted = redacted_key(doc_id, blank_set.id, 1)
            storage.put(redacted, b"img")
            session.add(
                BlankSetPageRow(
                    set_id=blank_set.id, page_no=1, image_key=redacted, selection_source="rule"
                )
            )
            session.add(
                BlankRow(
                    set_id=blank_set.id,
                    page_no=1,
                    order=1,
                    token_ids=[0],
                    bbox=[0, 0, 1, 1],
                    type="term",
                    style={},
                    answer="a",
                    variants=[],
                )
            )
            session.add(
                LLMCallRow(
                    set_id=blank_set.id,
                    kind="select",
                    attempt=1,
                    model="m",
                    outcome="ok",
                    latency_ms=1.0,
                )
            )
        await session.commit()
    return doc_id, set_ids


async def _count(sessions: Sessions, *where: object) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).where(*where)) or 0  # type: ignore[arg-type]


def test_cleanup_purges_deleted_and_setless_documents(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        deleted, deleted_sets = await _document(sessions, storage, deleted=2 * GRACE, sets=["done"])
        # 세트가 있어야 지운 뒤 유예만 본다. 세트가 없으면 세트 없는 문서로 바로 지운다.
        just_deleted, _ = await _document(
            sessions, storage, deleted=timedelta(minutes=5), sets=["done"]
        )
        setless, _ = await _document(sessions, storage, deleted=None, sets=[])
        alive, alive_sets = await _document(sessions, storage, deleted=None, sets=["done"])

        enqueued: list[uuid.UUID] = []

        async def no_enqueue(set_id: uuid.UUID) -> None:
            enqueued.append(set_id)  # 다른 테스트가 남긴 세트일 수 있어 여기 것만 본다

        async with sessions() as session:
            deleted_calls = list(
                await session.scalars(
                    select(LLMCallRow.id).where(LLMCallRow.set_id.in_(deleted_sets))
                )
            )
        assert len(deleted_calls) == 1

        counts = await cleanup(sessions, storage, no_enqueue, datetime.now(UTC))
        assert counts["documents"] >= 2  # 다른 테스트가 남긴 오래된 문서도 지울 수 있다

        for gone in (deleted, setless):
            assert await _count(sessions, DocumentRow.id == gone) == 0
            assert await _count(sessions, PageRow.document_id == gone) == 0
            assert not (tmp_path / "documents" / str(gone)).exists()
        assert await _count(sessions, BlankSetRow.id.in_(deleted_sets)) == 0
        assert await _count(sessions, BlankRow.set_id.in_(deleted_sets)) == 0
        assert await _count(sessions, BlankSetPageRow.set_id.in_(deleted_sets)) == 0
        # 비용 기록은 남고 세트 연결만 비운다(하루 비용 상한이 풀리지 않게).
        # 공유 DB 전체 개수가 아니라 이 테스트가 만든 기록을 id로 직접 본다.
        assert await _count(
            sessions, LLMCallRow.id.in_(deleted_calls), LLMCallRow.set_id.is_(None)
        ) == len(deleted_calls)

        for kept in (just_deleted, alive):
            assert await _count(sessions, DocumentRow.id == kept) == 1
            assert (tmp_path / "documents" / str(kept) / "source.pdf").exists()
        assert await _count(sessions, LLMCallRow.set_id.in_(alive_sets)) == 1

        assert not set(enqueued) & {*deleted_sets, *alive_sets}
        again = await cleanup(sessions, storage, no_enqueue, datetime.now(UTC))
        assert (again["documents"], again["orphans"]) == (0, 0)  # 두 번 돌아도 같다

    _run(test)


def test_cleanup_requeues_only_stuck_sets(tmp_path: Path) -> None:
    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        _, (stuck, fresh, waiting, lost, done) = await _document(
            sessions, storage, deleted=None, sets=["running", "queued", "queued", "queued", "done"]
        )
        # waiting: 큐에서 차례를 기다리는 세트(running 기준 30분은 넘었지만 queued 기준은 아님)
        # lost: 쪽지를 잃은 것으로 볼 만큼 오래된 queued
        now = datetime.now(UTC)
        async with sessions() as session:
            for ids, age in (
                ([stuck, done], timedelta(hours=1)),
                ([waiting], STUCK_AFTER + timedelta(minutes=1)),
                ([lost], QUEUED_STUCK_AFTER + timedelta(minutes=1)),
            ):
                await session.execute(
                    update(BlankSetRow).where(BlankSetRow.id.in_(ids)).values(updated_at=now - age)
                )
            await session.commit()

        enqueued: list[uuid.UUID] = []

        async def enqueue(set_id: uuid.UUID) -> None:
            enqueued.append(set_id)

        await cleanup(sessions, storage, enqueue, datetime.now(UTC))
        assert stuck in enqueued and lost in enqueued
        # 차례를 기다리는 queued는 다시 넣지 않는다(워커가 둘 이상이면 같은 세트를 두 번 돌린다).
        assert not {fresh, waiting, done} & set(enqueued)

        async def broken(_: uuid.UUID) -> None:
            raise ConnectionError("redis down")

        # Redis가 죽어도 정리 작업은 끝까지 돈다.
        counts = await cleanup(sessions, storage, broken, datetime.now(UTC))
        assert counts["requeued"] == 0

    _run(test)


def test_purge_skips_document_that_gained_a_set_after_selection(tmp_path: Path) -> None:
    """세트 없이 남은 옛 문서에 같은 PDF를 다시 올려 새 세트가 붙으면 지우지 않는다."""

    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        setless, _ = await _document(sessions, storage, deleted=None, sets=[])
        control, _ = await _document(sessions, storage, deleted=None, sets=[])
        now = datetime.now(UTC)
        # 고른 뒤 새 세트가 커밋된 상황: 문서 행은 그대로, 세트만 붙는다.
        async with sessions() as session:
            owner = await session.scalar(
                select(DocumentRow.owner_id).where(DocumentRow.id == setless)
            )
            session.add(
                BlankSetRow(
                    document_id=setless,
                    requested_by=owner,
                    idempotency_key=uuid.uuid4().hex,
                    request_hash="h",
                    preset_requested="concept",
                    seed=1,
                    progress_total=1,
                    status="queued",
                )
            )
            await session.commit()

        assert not await _purge_document(sessions, storage, setless, now)
        assert await _count(sessions, DocumentRow.id == setless) == 1
        assert await _count(sessions, BlankSetRow.document_id == setless) == 1
        assert (tmp_path / "documents" / str(setless) / "source.pdf").exists()
        # 세트가 끝까지 없는 문서는 지운다(위 검사가 아무것도 안 지우는 것이 아님을 확인).
        assert await _purge_document(sessions, storage, control, now)
        assert await _count(sessions, DocumentRow.id == control) == 0

    _run(test)


def test_cleanup_survives_file_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """파일 하나를 못 지워도 정리 작업은 끝까지 돌고 끝 로그의 숫자는 실제로 지운 것만 센다."""

    async def test(sessions: Sessions) -> None:
        storage = LocalStorage(tmp_path)
        orphan = uuid.uuid4()
        storage.put(source_key(orphan), b"pdf")
        _age(tmp_path / "documents", OLD, datetime.now(UTC).timestamp())

        def locked(self: LocalStorage, key: str) -> None:
            raise PermissionError(f"열려 있는 파일: {key}")

        async def no_enqueue(_: uuid.UUID) -> None:
            return None

        monkeypatch.setattr(LocalStorage, "delete_tree", locked)
        counts = await cleanup(sessions, storage, no_enqueue, datetime.now(UTC))
        assert counts["orphans"] == 0
        assert (tmp_path / "documents" / str(orphan)).exists()  # 못 지웠으니 다음 실행이 다시 한다

    _run(test)


def test_orphan_paths_ignores_files_that_vanish_while_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """워커의 os.replace와 겹쳐 stat 직전에 사라진 임시 파일은 건너뛴다.

    예외 하나로 정리 작업 전체가 멈추지 않아야 한다.
    """
    now = 1_000_000_000.0
    doc = uuid.uuid4()
    storage = LocalStorage(tmp_path)
    storage.put(source_key(doc), b"pdf")
    storage.put(f"documents/{doc}/pages/v1/.1.json.abcd.tmp", b"half")
    _age(tmp_path / "documents", OLD, now)
    real_stat = Path.stat

    def vanishing(self: Path, **kwargs: object) -> os.stat_result:
        if self.name.endswith(".tmp"):
            raise FileNotFoundError(self.name)
        return real_stat(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", vanishing)
    assert orphan_paths(tmp_path, {doc}, set(), now - GRACE.total_seconds()) == []
