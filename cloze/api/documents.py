"""문서 API(데이터 계약 2절). 업로드, 내 문서 목록, 다시 만들기, 문서 삭제.

업로드: 검사 → 원본 저장 → 세트를 queued로 기록 → 작업 등록 → 202 {document_id, blank_set_id}.
다시 만들기: 같은 문서로 새 seed의 세트를 기록 → 작업 등록 → 202 {blank_set_id}.
없는 문서, 남의 문서, 삭제 표시한 문서는 모두 같은 not_found다(ADR-006).
"""

import hashlib
import logging
import secrets
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Header, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import exists, select

from cloze.api.auth import Db, current_user
from cloze.api.errors import ApiError
from cloze.api.pdf_check import check_pdf
from cloze.config import Settings
from cloze.infra.db.blank_sets import BlankSetRow, create_or_get_blank_set, find_by_idempotency_key
from cloze.infra.db.documents import FILENAME_MAX, DocumentRow, save_document
from cloze.infra.db.users import UserRow
from cloze.infra.storage import LocalStorage

logger = logging.getLogger(__name__)
router = APIRouter()

User = Annotated[UserRow, Depends(current_user)]
IdempotencyKey = Annotated[uuid.UUID, Header(alias="Idempotency-Key")]
Preset = Literal["auto", "vocab", "concept", "number", "definition"]
_DIFFERENT = "같은 요청 키로 다른 내용을 보냈어요."


async def enqueue(set_id: uuid.UUID) -> None:
    # 워커 모듈은 import할 때 브로커를 만든다. API를 import만 하는 테스트가 Redis 설정에
    # 묶이지 않게 쓸 때 가져온다.
    from cloze.worker import process_set

    await process_set.kiq(str(set_id))


async def _accepted(db: Db, blank_set: BlankSetRow, request_hash: str) -> dict[str, str]:
    """같은 요청 키로 이미 만든 세트를 돌려준다."""
    if blank_set.request_hash != request_hash:
        raise ApiError("invalid_request", _DIFFERENT)
    document = await db.get(DocumentRow, blank_set.document_id)
    if document is None or document.deleted_at is not None:
        # 응답을 잃은 사이 다른 탭에서 문서를 지웠다. 202를 주면 폴링이 바로 404를 받으므로
        # 다시 만들기(_my_document)와 같게 not_found로 답한다(#157 리뷰).
        raise _not_found()
    return {"document_id": str(blank_set.document_id), "blank_set_id": str(blank_set.id)}


def _not_found() -> ApiError:
    return ApiError("not_found", "찾을 수 없어요.")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _start(db: Db, new: BlankSetRow) -> BlankSetRow | None:
    """세트를 넣고 작업을 등록한다. 같은 키가 거의 동시에 와서 먼저 들어간 세트가 있으면
    등록하지 않고 그 세트를 돌려준다(None이면 new를 등록했다)."""
    blank_set = await create_or_get_blank_set(db, new)
    await db.commit()
    if blank_set is not new:
        return blank_set
    try:
        await enqueue(new.id)
    except Exception:
        # queued로 남기면 같은 키의 재요청이 등록 없이 그 세트를 돌려줘 끝나지 않는다.
        # 세트를 지우고 5xx로 답한다: 화면이 같은 키로 다시 보내면 새로 만들어 등록한다.
        # 등록은 됐는데 응답만 실패했다면 워커는 지워진 세트를 찾지 못하고 그냥 끝난다.
        logger.warning("세트 %s 작업 등록 실패, 세트를 지움", new.id, exc_info=True)
        await db.delete(new)
        await db.commit()
        raise ApiError(
            "queue_unavailable", "지금은 받을 수 없어요. 잠시 후 다시 보내 주세요."
        ) from None
    return None


async def _my_document(db: Db, user: UserRow, document_id: str) -> DocumentRow:
    try:
        parsed = uuid.UUID(document_id)
    except ValueError:
        raise _not_found() from None  # 모양이 틀린 ID도 같게 답한다
    document = await db.get(DocumentRow, parsed)
    if document is None or document.owner_id != user.id or document.deleted_at is not None:
        logger.info("문서 %s 없음·남의 것·삭제 표시됨(요청 사용자 %s)", document_id, user.id)
        raise _not_found()
    # 이 확인과 세트 넣기 사이에 삭제가 커밋되면 지운 문서에 세트가 생길 수 있다. 워커가 시작할 때
    # deleted_at을 보고 document_deleted로 끝내므로(#52) 잠그지 않고 감수한다.
    return document


@router.post("/documents", status_code=202)
async def upload(
    request: Request,
    db: Db,
    user: User,
    file: Annotated[UploadFile, File()],
    idempotency_key: IdempotencyKey,
    preset: Annotated[Preset, Form()] = "auto",
) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    # 한도 + 1바이트까지만 읽는다. 큰 파일을 통째로 메모리에 올리지 않고도 넘었는지 안다.
    pdf = await file.read(settings.upload_max_bytes + 1)
    if len(pdf) > settings.upload_max_bytes:
        raise ApiError("file_too_large", "파일이 너무 커요.")
    sha256 = hashlib.sha256(pdf).hexdigest()
    request_hash = _hash(f"{sha256}:{preset}")
    key = str(idempotency_key)

    # 중복 요청이면 검사·저장 없이 기존 세트를 돌려준다. 작업도 다시 등록하지 않는다:
    # 멈춘 세트의 재등록은 정리 작업 한 곳에서만 한다(신뢰성 설계 1.1, #30: v1에는 없다).
    existing = await find_by_idempotency_key(db, user.id, key)
    if existing is not None:
        return await _accepted(db, existing, request_hash)

    pages = await check_pdf(pdf, settings)
    # macOS 브라우저는 한글 이름을 자모로 풀어(NFD) 보내기도 한다. 모아 쓰기(NFC)로 맞춰야
    # 같은 이름을 같다고 보고 번호를 붙인다.
    filename = unicodedata.normalize("NFC", file.filename or "document.pdf")[:FILENAME_MAX]
    storage: LocalStorage = request.app.state.storage  # create_app이 한 번 만든다(#127)
    document = await save_document(db, storage, user.id, filename, pdf, pages)
    # 같은 PDF를 늦게 올린 요청이 고유 인덱스에서 기다리지 않게 바로 커밋한다(save_document 참고).
    await db.commit()

    new = BlankSetRow(
        document_id=document.id,
        requested_by=user.id,
        idempotency_key=key,
        request_hash=request_hash,
        preset_requested=preset,
        seed=secrets.randbelow(2**31),
        progress_total=pages,
    )
    earlier = await _start(db, new)
    if earlier is not None:  # 같은 키가 거의 동시에 두 번 왔다
        return await _accepted(db, earlier, request_hash)
    return {"document_id": str(document.id), "blank_set_id": str(new.id)}


class RemakeIn(BaseModel):
    preset: Preset = "auto"


@router.post("/documents/{document_id}/blank-sets", status_code=202)
async def remake(
    document_id: str, body: RemakeIn, db: Db, user: User, idempotency_key: IdempotencyKey
) -> dict[str, str]:
    document = await _my_document(db, user, document_id)
    # 요청 키는 업로드와 같은 공간이라, 업로드에 쓴 키를 여기 보내도 지문이 달라 거절된다.
    request_hash = _hash(f"remake:{document.id}:{body.preset}")
    key = str(idempotency_key)
    existing = await find_by_idempotency_key(db, user.id, key)
    if existing is not None:
        return {"blank_set_id": (await _accepted(db, existing, request_hash))["blank_set_id"]}

    # 새 seed만 정한다. 이전 세트에서 쓴 칸을 피하는 것은 v1에 없다(#54 조정, 후속 이슈).
    new = BlankSetRow(
        document_id=document.id,
        requested_by=user.id,
        idempotency_key=key,
        request_hash=request_hash,
        preset_requested=body.preset,
        seed=secrets.randbelow(2**31),
        progress_total=document.page_count,
    )
    earlier = await _start(db, new)
    if earlier is not None:
        return {"blank_set_id": (await _accepted(db, earlier, request_hash))["blank_set_id"]}
    return {"blank_set_id": str(new.id)}


class SetSummaryOut(BaseModel):
    blank_set_id: uuid.UUID
    preset_applied: str | None
    status: str
    created_at: datetime


class DocumentOut(BaseModel):
    document_id: uuid.UUID
    filename: str
    blank_sets: list[SetSummaryOut]


@router.get("/documents", response_model=list[DocumentOut])
async def list_documents(db: Db, user: User) -> list[DocumentOut]:
    documents = (
        await db.scalars(
            select(DocumentRow)
            .where(
                DocumentRow.owner_id == user.id,
                DocumentRow.deleted_at.is_(None),
                # 등록에 실패해 세트를 지운 문서(#142)는 올리지 않은 것과 같으니 숨긴다.
                exists().where(BlankSetRow.document_id == DocumentRow.id),
            )
            .order_by(DocumentRow.created_at.desc())
        )
    ).all()
    sets = (
        await db.scalars(
            select(BlankSetRow)
            .where(BlankSetRow.document_id.in_([d.id for d in documents]))
            .order_by(BlankSetRow.created_at.desc())
        )
    ).all()
    by_document: dict[uuid.UUID, list[SetSummaryOut]] = {d.id: [] for d in documents}
    for s in sets:
        by_document[s.document_id].append(
            SetSummaryOut(
                blank_set_id=s.id,
                preset_applied=s.preset_applied,
                status=s.status,
                created_at=s.created_at,
            )
        )
    return [
        DocumentOut(document_id=d.id, filename=d.filename, blank_sets=by_document[d.id])
        for d in documents
    ]


@router.delete("/documents/{document_id}", status_code=204)
async def delete_document(document_id: str, db: Db, user: User) -> Response:
    document = await _my_document(db, user, document_id)
    # 표시만 한다. 세트·빈칸·시도·파일의 실제 삭제는 정리 작업(#30)이 한다.
    # 처리 중인 세트는 워커가 쪽마다 deleted_at을 보고 document_deleted로 끝낸다(#52).
    document.deleted_at = datetime.now(UTC)
    await db.commit()
    return Response(status_code=204)
