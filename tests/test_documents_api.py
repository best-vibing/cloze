"""POST /documents(#50). DB가 필요하다: 로컬에 없으면 건너뛰고 CI에서는 실패시킨다."""

import asyncio
import json
import os
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from cloze.api import documents
from cloze.api.app import create_app
from cloze.api.auth import COOKIE, sign
from cloze.config import Settings, load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.users import UserRow

ORIGIN = "http://testserver"
SECRET = "test-secret-" + "x" * 32
PDF = (Path(__file__).parent / "fixtures" / "sample.pdf").read_bytes()
OTHER_PDF = (Path(__file__).parent / "fixtures" / "korean.pdf").read_bytes()


def _db[T](work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = make_engine(load_settings())
        try:
            async with make_sessionmaker(engine)() as session:
                result = await work(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    try:
        return asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")


async def _new_user(session: AsyncSession) -> uuid.UUID:
    # 비밀번호 확인을 거치지 않고 쿠키를 직접 서명하므로 해시는 아무 값이나 넣는다.
    user = UserRow(login_id=f"test-{uuid.uuid4().hex[:8]}", password_hash="x", display_name="t")
    session.add(user)
    await session.flush()
    return user.id


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []

    async def fake(set_id: uuid.UUID) -> None:
        calls.append(set_id)

    monkeypatch.setattr(documents, "enqueue", fake)
    return calls


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(
        public_origin=ORIGIN,
        static_dir=tmp_path / "no-frontend",
        storage_dir=tmp_path / "storage",
        session_secret=SecretStr(SECRET),
        image_signing_key=SecretStr("image-" + "y" * 32),
        cookie_secure=False,
        **overrides,
    )


def _client(tmp_path: Path, **overrides: Any) -> TestClient:
    options = {"loop_factory": asyncio.SelectorEventLoop}
    app = create_app(_settings(tmp_path, **overrides))
    return TestClient(app, headers={"Origin": ORIGIN}, backend_options=options)


def _cookie(user_id: uuid.UUID) -> str:
    return sign({"uid": str(user_id), "ver": 0, "exp": time.time() + 60}, SECRET.encode())


def _unread_upload(
    tmp_path: Path, headers: dict[str, str], root_path: str = ""
) -> tuple[int, str, int]:
    """앱을 ASGI로 직접 불러 (상태, 오류 코드, 본문 조각을 읽은 횟수)를 돌려준다.

    DB는 쓰지 않는다.
    """
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        # 미들웨어가 없으면 FastAPI가 이 조각을 끝까지 읽는다(3조각에서 끝낸다).
        return {"type": "http.request", "body": b"x" * 1024, "more_body": reads < 3}

    sent: list[MutableMapping[str, Any]] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    # 실제 업로드처럼 multipart로 보낸다. Content-Type이 없으면 FastAPI가 본문을 읽지 않아
    # 미들웨어가 없어도 통과해 버린다.
    headers = {"origin": ORIGIN, "content-type": "multipart/form-data; boundary=b", **headers}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"{root_path}/documents",
        "raw_path": f"{root_path}/documents".encode(),
        "query_string": b"",
        "root_path": root_path,
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "client": ("test", 1),
        "server": ("testserver", 80),
    }
    app = create_app(_settings(tmp_path))
    asyncio.run(app(scope, receive, send), loop_factory=asyncio.SelectorEventLoop)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body)["error"]["code"], reads


@pytest.fixture
def client(tmp_path: Path, enqueued: list[uuid.UUID]) -> Iterator[TestClient]:
    user_id = _db(_new_user)
    with _client(tmp_path) as c:
        c.cookies.set(COOKIE, _cookie(user_id))
        yield c


def _upload(
    c: TestClient, key: str | None = None, pdf: bytes = PDF, name: str = "a.pdf", **form: str
) -> Any:
    headers = {"Idempotency-Key": key or str(uuid.uuid4())}
    return c.post(
        "/documents", files={"file": (name, pdf, "application/pdf")}, data=form, headers=headers
    )


def _rows(set_id: str) -> tuple[BlankSetRow, DocumentRow]:
    async def get(session: AsyncSession) -> tuple[BlankSetRow, DocumentRow]:
        blank_set = await session.get(BlankSetRow, uuid.UUID(set_id))
        assert blank_set is not None
        document = await session.get(DocumentRow, blank_set.document_id)
        assert document is not None
        return blank_set, document

    return _db(get)


def test_upload_queues_set_and_enqueues_once(client: TestClient, enqueued: list[uuid.UUID]) -> None:
    res = _upload(client, preset="concept")
    assert res.status_code == 202
    body = res.json()
    blank_set, document = _rows(body["blank_set_id"])
    assert str(document.id) == body["document_id"]
    assert blank_set.status == "queued" and blank_set.preset_requested == "concept"
    assert blank_set.progress_total == document.page_count >= 1
    assert enqueued == [blank_set.id]


def test_same_key_returns_same_set_without_enqueue(
    client: TestClient, enqueued: list[uuid.UUID]
) -> None:
    key = str(uuid.uuid4())
    first = _upload(client, key)
    again = _upload(client, key)
    assert again.status_code == 202 and again.json() == first.json()
    assert len(enqueued) == 1

    for different in ({"preset": "vocab"}, {"pdf": OTHER_PDF}):
        res = _upload(client, key, **different)
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "invalid_request"


def test_same_pdf_reuses_document_with_new_set(client: TestClient) -> None:
    first = _upload(client).json()
    second = _upload(client).json()
    assert second["document_id"] == first["document_id"]
    assert second["blank_set_id"] != first["blank_set_id"]


def test_same_name_different_pdf_is_listed_with_number(client: TestClient) -> None:
    _upload(client, name="강의.pdf")
    # macOS 브라우저처럼 자모로 푼(NFD) 이름도 같은 이름으로 본다.
    _upload(client, pdf=OTHER_PDF, name=unicodedata.normalize("NFD", "강의.pdf"))
    names = [d["filename"] for d in client.get("/documents").json()]
    assert names == ["강의 (1).pdf", "강의.pdf"]


def test_bad_requests_are_rejected(client: TestClient) -> None:
    no_key = client.post("/documents", files={"file": ("a.pdf", PDF, "application/pdf")})
    bad_key = _upload(client, "not-a-uuid")
    bad_preset = _upload(client, preset="everything")
    not_pdf = _upload(client, pdf=b"hello")
    for res, status, code in (
        (no_key, 422, "invalid_request"),
        (bad_key, 422, "invalid_request"),
        (bad_preset, 422, "invalid_request"),
        (not_pdf, 415, "not_pdf"),
    ):
        assert (res.status_code, res.json()["error"]["code"]) == (status, code)


def test_too_large_file_is_rejected(tmp_path: Path, enqueued: list[uuid.UUID]) -> None:
    user_id = _db(_new_user)
    with _client(tmp_path, upload_max_bytes=len(PDF) - 1) as c:
        c.cookies.set(COOKIE, _cookie(user_id))
        res = _upload(c)
    assert res.status_code == 413 and res.json()["error"]["code"] == "file_too_large"
    assert enqueued == []


def test_upload_needs_login(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        res = _upload(c)
    assert (res.status_code, res.json()["error"]["code"]) == (401, "unauthorized")


def test_enqueue_failure_removes_set_so_same_key_can_retry(
    client: TestClient, enqueued: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_: uuid.UUID) -> None:
        raise ConnectionError("redis down")

    key = str(uuid.uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(documents, "enqueue", broken)
        res = _upload(client, key)
    assert (res.status_code, res.json()["error"]["code"]) == (503, "queue_unavailable")

    # 세트가 남아 있으면 같은 키의 재요청이 등록 없이 그 세트를 돌려줘 멈춘다.
    again = _upload(client, key)
    assert again.status_code == 202
    assert enqueued == [uuid.UUID(again.json()["blank_set_id"])]


# 아래 셋은 미들웨어가 본문을 읽기 전에 거절하는지 본다. DB가 필요 없어 로컬에서도 돈다.
def test_upload_without_login_is_rejected_before_reading_body(tmp_path: Path) -> None:
    status, code, reads = _unread_upload(tmp_path, {"content-length": str(25 * 1024 * 1024)})
    assert (status, code, reads) == (401, "unauthorized", 0)


def test_upload_over_limit_is_rejected_before_reading_body(tmp_path: Path) -> None:
    cookie = f"{COOKIE}={_cookie(uuid.uuid4())}"
    status, code, reads = _unread_upload(
        tmp_path, {"cookie": cookie, "content-length": str(25 * 1024 * 1024)}
    )
    assert (status, code, reads) == (413, "file_too_large", 0)


def test_upload_without_content_length_is_rejected(tmp_path: Path) -> None:
    cookie = f"{COOKIE}={_cookie(uuid.uuid4())}"
    status, code, reads = _unread_upload(tmp_path, {"cookie": cookie})
    assert (status, code, reads) == (422, "invalid_request", 0)


def test_upload_from_other_origin_is_rejected_first(tmp_path: Path) -> None:
    other = {"origin": "http://evil.example", "content-length": str(25 * 1024 * 1024)}
    status, code, reads = _unread_upload(tmp_path, other)
    assert (status, code, reads) == (403, "forbidden_origin", 0)


def test_upload_check_runs_under_root_path(tmp_path: Path) -> None:
    length = {"content-length": str(25 * 1024 * 1024)}
    status, code, reads = _unread_upload(tmp_path, length, root_path="/api")
    assert (status, code, reads) == (401, "unauthorized", 0)


def _remake(c: TestClient, document_id: str, key: str, preset: str = "concept") -> Any:
    return c.post(
        f"/documents/{document_id}/blank-sets",
        json={"preset": preset},
        headers={"Idempotency-Key": key},
    )


def test_list_shows_only_my_documents_with_sets(tmp_path: Path, client: TestClient) -> None:
    first = _upload(client, preset="vocab").json()
    second = _upload(client, pdf=OTHER_PDF).json()
    other_user = _db(_new_user)
    with _client(tmp_path) as other:
        other.cookies.set(COOKIE, _cookie(other_user))
        _upload(other)
        assert other.get("/documents").json()[0]["document_id"] not in (
            first["document_id"],
            second["document_id"],
        )

    res = client.get("/documents")
    assert res.status_code == 200
    listed = res.json()
    assert [d["document_id"] for d in listed] == [second["document_id"], first["document_id"]]
    (summary,) = listed[1]["blank_sets"]
    assert summary["blank_set_id"] == first["blank_set_id"]
    assert (summary["status"], summary["preset_applied"]) == ("queued", None)
    assert set(summary) == {"blank_set_id", "preset_applied", "status", "created_at"}


def test_remake_makes_new_set_once_per_key(client: TestClient, enqueued: list[uuid.UUID]) -> None:
    uploaded = _upload(client).json()
    key = str(uuid.uuid4())
    res = _remake(client, uploaded["document_id"], key)
    again = _remake(client, uploaded["document_id"], key)
    assert res.status_code == again.status_code == 202
    assert res.json() == again.json() and set(res.json()) == {"blank_set_id"}
    remade, _ = _rows(res.json()["blank_set_id"])
    first, _ = _rows(uploaded["blank_set_id"])
    assert remade.document_id == first.document_id and remade.preset_requested == "concept"
    assert enqueued == [first.id, remade.id]  # 같은 키의 두 번째 요청은 등록하지 않는다

    different = _remake(client, uploaded["document_id"], key, preset="vocab")
    assert (different.status_code, different.json()["error"]["code"]) == (422, "invalid_request")
    new_key = _remake(client, uploaded["document_id"], str(uuid.uuid4()))
    assert new_key.status_code == 202
    # 업로드에 쓴 키를 다시 만들기에 보내면 지문이 달라 거절한다.
    upload_key = str(uuid.uuid4())
    assert _upload(client, upload_key).status_code == 202
    reused = _remake(client, uploaded["document_id"], upload_key)
    assert (reused.status_code, reused.json()["error"]["code"]) == (422, "invalid_request")


def test_delete_hides_document_everywhere(tmp_path: Path, client: TestClient) -> None:
    uploaded = _upload(client).json()
    doc = uploaded["document_id"]
    other_user = _db(_new_user)
    with _client(tmp_path) as other:
        other.cookies.set(COOKIE, _cookie(other_user))
        assert other.delete(f"/documents/{doc}").status_code == 404  # 남의 문서
        assert _remake(other, doc, str(uuid.uuid4())).status_code == 404

    assert client.delete(f"/documents/{doc}").status_code == 204
    assert client.get("/documents").json() == []
    for res in (
        client.get(f"/blank-sets/{uploaded['blank_set_id']}"),
        _remake(client, doc, str(uuid.uuid4())),
        client.delete(f"/documents/{doc}"),  # 이미 지운 문서
        client.delete("/documents/not-a-uuid"),
    ):
        assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    # 지운 뒤 같은 PDF를 올리면 새 문서가 된다(계약 4절).
    assert _upload(client).json()["document_id"] != doc


def test_list_hides_document_whose_set_was_removed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_: uuid.UUID) -> None:
        raise ConnectionError("redis down")

    with monkeypatch.context() as patch:
        patch.setattr(documents, "enqueue", broken)
        assert _upload(client).status_code == 503  # 문서는 남고 세트만 지워진다
    assert client.get("/documents").json() == []


def test_resent_upload_for_deleted_document_is_not_found(client: TestClient) -> None:
    key = str(uuid.uuid4())
    uploaded = _upload(client, key).json()
    assert client.delete(f"/documents/{uploaded['document_id']}").status_code == 204
    res = _upload(client, key)  # 응답을 잃은 첫 탭이 같은 키로 다시 보냄
    assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
