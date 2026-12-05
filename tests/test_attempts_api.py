"""POST /blank-sets/{id}/attempts(#56). 워커 없이 DB 행을 직접 넣는다.

로컬에 DB가 없으면 DB를 쓰는 테스트는 건너뛰고, CI에서는 실패시킨다(test_blank_sets_api와 같다).
API가 자기 세션으로 읽으므로 행을 커밋하고, 테스트가 끝나면 지운다.
"""

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from cloze.api.app import create_app
from cloze.api.auth import COOKIE, sign
from cloze.config import Settings, load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.attempts import AttemptRow
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import BlankRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.users import UserRow

ORIGIN = "http://testserver"
SESSION_SECRET = "session-" + "s" * 32
# 칸 순서대로 (정답, 종류). 세 번째는 숫자 칸이다.
ANSWERS = (("mitochondria", "term"), ("ribosome", "term"), ("3.14", "number"))


def _run[T](work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = make_engine(load_settings())
        try:
            async with make_sessionmaker(engine)() as session:
                result = await work(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    try:
        # Windows 기본 이벤트 루프(Proactor)는 psycopg 비동기 모드를 지원하지 않는다.
        return asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")


@dataclass
class Made:
    set_id: uuid.UUID
    blank_ids: list[str]  # ANSWERS 순서


@dataclass
class Seed:
    """테스트용 행을 넣고, 끝나면 넣은 것만 지운다."""

    users: list[uuid.UUID] = field(default_factory=list)

    def user(self) -> uuid.UUID:
        async def work(session: AsyncSession) -> uuid.UUID:
            row = UserRow(login_id=f"t-{uuid.uuid4().hex[:8]}", password_hash="x", display_name="t")
            session.add(row)
            await session.flush()
            return row.id

        user_id = _run(work)
        self.users.append(user_id)
        return user_id

    def blank_set(self, owner: uuid.UUID, status: str = "done", *, deleted: bool = False) -> Made:
        async def work(session: AsyncSession) -> Made:
            doc = DocumentRow(
                owner_id=owner,
                sha256=uuid.uuid4().hex,
                filename=f"t-{uuid.uuid4().hex[:8]}.pdf",  # 같은 사용자의 이름은 고유하다
                page_count=1,
                size_bytes=1,
                source_key="t",
                deleted_at=datetime.now(UTC) if deleted else None,
            )
            session.add(doc)
            await session.flush()
            blank_set = BlankSetRow(
                document_id=doc.id,
                requested_by=owner,
                idempotency_key=uuid.uuid4().hex,
                request_hash="h",
                preset_requested="auto",
                seed=1,
                status=status,
                progress_total=1,
            )
            session.add(blank_set)
            await session.flush()
            blanks = [
                BlankRow(
                    set_id=blank_set.id,
                    page_no=1,
                    order=order,
                    token_ids=[order],
                    bbox=[0.1, 0.2, 0.3, 0.25],
                    type=kind,
                    hint=None,
                    style={},
                    answer=answer,
                    variants=[],
                    answer_group=None,
                )
                for order, (answer, kind) in enumerate(ANSWERS, start=1)
            ]
            session.add_all(blanks)
            await session.flush()
            return Made(blank_set.id, [str(b.id) for b in blanks])

        return _run(work)

    def attempts(self, set_id: uuid.UUID) -> list[AttemptRow]:
        async def work(session: AsyncSession) -> list[AttemptRow]:
            result = await session.execute(select(AttemptRow).where(AttemptRow.set_id == set_id))
            return list(result.scalars())

        return _run(work)

    def mark_revealed(self, attempt_id: str) -> None:
        async def work(session: AsyncSession) -> None:
            await session.execute(
                update(AttemptRow)
                .where(AttemptRow.id == uuid.UUID(attempt_id))
                .values(revealed_at=datetime.now(UTC))
            )

        _run(work)

    def cleanup(self) -> None:
        if not self.users:
            return

        async def work(session: AsyncSession) -> None:
            sets = BlankSetRow.requested_by.in_(self.users)
            set_ids = BlankSetRow.__table__.select().with_only_columns(BlankSetRow.id).where(sets)
            await session.execute(delete(AttemptRow).where(AttemptRow.set_id.in_(set_ids)))
            await session.execute(delete(BlankRow).where(BlankRow.set_id.in_(set_ids)))
            await session.execute(delete(BlankSetRow).where(sets))
            await session.execute(delete(DocumentRow).where(DocumentRow.owner_id.in_(self.users)))
            await session.execute(delete(UserRow).where(UserRow.id.in_(self.users)))

        _run(work)


@pytest.fixture
def seed() -> Iterator[Seed]:
    s = Seed()
    yield s
    s.cleanup()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(
        public_origin=ORIGIN,
        static_dir=tmp_path / "no-frontend",
        session_secret=SecretStr(SESSION_SECRET),
        image_signing_key=SecretStr("image-" + "i" * 32),
        cookie_secure=False,
        storage_dir=tmp_path / "storage",
    )
    options = {"loop_factory": asyncio.SelectorEventLoop}
    with TestClient(create_app(settings), headers={"Origin": ORIGIN}, backend_options=options) as c:
        yield c


def _as(c: TestClient, user_id: uuid.UUID) -> TestClient:
    token = sign(
        {"uid": str(user_id), "ver": 0, "exp": time.time() + 3600}, SESSION_SECRET.encode()
    )
    c.cookies.clear()
    c.cookies.set(COOKIE, token)
    return c


def _submit(c: TestClient, set_id: uuid.UUID | str, answers: dict[str, str]) -> dict[str, Any]:
    res = c.post(f"/blank-sets/{set_id}/attempts", json={"answers": answers})
    return {"status": res.status_code, **res.json()}


# --- DB 없이 ---


def test_needs_login(client: TestClient) -> None:
    res = client.post(f"/blank-sets/{uuid.uuid4()}/attempts", json={"answers": {}})
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "unauthorized"


# --- 제출 ---


def test_submit_grades_and_saves(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    a, b, n = made.blank_ids
    body = _submit(
        _as(client, owner),
        made.set_id,
        {a: " Mitochondria ", b: "ribosme", n: "3.141", "not-a-blank": "x"},
    )
    assert body["status"] == 200
    # 대소문자·공백 무시 → correct, 5자 이상 한 글자 차이 → near, 숫자 허용 범위 → correct
    assert body["results"] == {a: "correct", b: "near", n: "correct"}
    assert body["score"] == pytest.approx(2 / 3)  # near는 점수에 넣지 않는다
    assert body["after_reveal"] is False

    [saved] = seed.attempts(made.set_id)
    assert str(saved.id) == body["attempt_id"]
    assert saved.user_id == owner
    assert saved.answers == {a: " Mitochondria ", b: "ribosme", n: "3.141"}  # 없는 칸 id는 버린다
    assert saved.results == body["results"]
    assert saved.revealed_at is None


def test_missing_answers_are_wrong(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    body = _submit(_as(client, owner), made.set_id, {})
    assert body["results"] == dict.fromkeys(made.blank_ids, "wrong")
    assert body["score"] == 0.0


def test_no_limit_and_after_reveal(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    c = _as(client, owner)
    first = _submit(c, made.set_id, {})
    second = _submit(c, made.set_id, {})
    assert (first["after_reveal"], second["after_reveal"]) == (False, False)

    seed.mark_revealed(second["attempt_id"])
    third = _submit(c, made.set_id, {})
    assert third["after_reveal"] is True
    assert len(seed.attempts(made.set_id)) == 3


def test_reveal_of_other_user_does_not_count(client: TestClient, seed: Seed) -> None:
    # 세트는 주인만 볼 수 있지만, after_reveal은 사용자별로 센다는 것을 DB 함수 수준에서 확인한다.
    owner, other = seed.user(), seed.user()
    made = seed.blank_set(owner)
    first = _submit(_as(client, owner), made.set_id, {})

    async def move(session: AsyncSession) -> None:
        await session.execute(
            update(AttemptRow)
            .where(AttemptRow.id == uuid.UUID(first["attempt_id"]))
            .values(user_id=other, revealed_at=datetime.now(UTC))
        )

    _run(move)
    assert _submit(client, made.set_id, {})["after_reveal"] is False


@pytest.mark.parametrize("status", ["queued", "running"])
def test_not_ready_while_processing(client: TestClient, seed: Seed, status: str) -> None:
    owner = seed.user()
    made = seed.blank_set(owner, status)
    body = _submit(_as(client, owner), made.set_id, {})
    assert (body["status"], body["error"]["code"]) == (409, "not_ready")
    assert seed.attempts(made.set_id) == []


def test_hidden_sets_are_not_found(client: TestClient, seed: Seed) -> None:
    owner, other = seed.user(), seed.user()
    made = seed.blank_set(owner)
    deleted = seed.blank_set(owner, deleted=True)
    cases: list[tuple[uuid.UUID, uuid.UUID | str]] = [
        (other, made.set_id),  # 남의 세트
        (owner, deleted.set_id),  # 삭제 표시한 문서의 세트
        (owner, uuid.uuid4()),  # 없는 세트
        (owner, "not-a-uuid"),  # 모양이 틀린 ID
    ]
    for user_id, set_id in cases:
        body = _submit(_as(client, user_id), set_id, {})
        assert (body["status"], body["error"]["code"]) == (404, "not_found")
    assert seed.attempts(made.set_id) == []


def test_too_long_answer_is_rejected(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    body = _submit(_as(client, owner), made.set_id, {made.blank_ids[0]: "x" * 201})
    assert (body["status"], body["error"]["code"]) == (422, "invalid_request")


# --- 시도 목록 ---


def _attempts(c: TestClient, set_id: uuid.UUID | str) -> Any:
    res = c.get(f"/blank-sets/{set_id}/attempts")
    return res.status_code, res.json()


def test_list_shows_first_and_review(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    c = _as(client, owner)
    first = _submit(c, made.set_id, {made.blank_ids[0]: "mitochondria"})
    c.post(f"/attempts/{first['attempt_id']}/reveal")
    second = _submit(c, made.set_id, {})

    status, body = _attempts(c, made.set_id)
    assert status == 200
    assert [a["attempt_id"] for a in body] == [first["attempt_id"], second["attempt_id"]]
    assert set(body[0]) == {"attempt_id", "submitted_at", "score", "after_reveal", "revealed_at"}
    assert (body[0]["after_reveal"], body[1]["after_reveal"]) == (False, True)
    assert body[0]["score"] == pytest.approx(1 / 3)
    assert body[0]["revealed_at"] is not None
    assert body[1]["revealed_at"] is None


def test_list_is_only_mine_and_hides_other_sets(client: TestClient, seed: Seed) -> None:
    owner, other = seed.user(), seed.user()
    made = seed.blank_set(owner)
    _submit(_as(client, owner), made.set_id, {})
    assert _attempts(_as(client, owner), seed.blank_set(owner).set_id) == (200, [])
    status, body = _attempts(_as(client, other), made.set_id)
    assert (status, body["error"]["code"]) == (404, "not_found")


# --- 정답 공개 ---


def test_reveal_returns_answers_and_keeps_first_time(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    c = _as(client, owner)
    attempt = _submit(c, made.set_id, {})["attempt_id"]

    res = c.post(f"/attempts/{attempt}/reveal")
    assert res.status_code == 200
    assert res.json() == {
        "answers": dict(zip(made.blank_ids, [a for a, _ in ANSWERS], strict=True))
    }
    [saved] = seed.attempts(made.set_id)
    first_time = saved.revealed_at
    assert first_time is not None

    assert c.post(f"/attempts/{attempt}/reveal").status_code == 200  # 다시 눌러도 된다
    [saved] = seed.attempts(made.set_id)
    assert saved.revealed_at == first_time  # 처음 본 시각은 바뀌지 않는다


def test_reveal_is_post_only(client: TestClient, seed: Seed) -> None:
    owner = seed.user()
    made = seed.blank_set(owner)
    c = _as(client, owner)
    attempt = _submit(c, made.set_id, {})["attempt_id"]
    assert c.get(f"/attempts/{attempt}/reveal").status_code == 405
    [saved] = seed.attempts(made.set_id)
    assert saved.revealed_at is None


def test_reveal_hidden_attempts_are_not_found(client: TestClient, seed: Seed) -> None:
    owner, other = seed.user(), seed.user()
    made = seed.blank_set(owner)
    attempt = _submit(_as(client, owner), made.set_id, {})["attempt_id"]

    async def delete_document(session: AsyncSession) -> None:
        doc_id = select(BlankSetRow.document_id).where(BlankSetRow.id == made.set_id)
        await session.execute(
            update(DocumentRow)
            .where(DocumentRow.id.in_(doc_id))
            .values(deleted_at=datetime.now(UTC))
        )

    cases: list[tuple[uuid.UUID, str]] = [
        (other, attempt),  # 남의 시도
        (owner, str(uuid.uuid4())),  # 없는 시도
        (owner, "not-a-uuid"),  # 모양이 틀린 ID
    ]
    for user_id, attempt_id in cases:
        res = _as(client, user_id).post(f"/attempts/{attempt_id}/reveal")
        assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    _run(delete_document)
    res = _as(client, owner).post(f"/attempts/{attempt}/reveal")  # 삭제 표시한 문서의 시도
    assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    [saved] = seed.attempts(made.set_id)
    assert saved.revealed_at is None
