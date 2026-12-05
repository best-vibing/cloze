"""documents 테이블과 저장 함수. 필드는 docs/design/data-contract.md 4절 documents 행이다.

PDF 본문은 파일 저장소에, DB에는 위치·지문(sha256)·크기만 둔다(#28). 커밋은 호출하는 쪽이 한다.
"""

import asyncio
import hashlib
import itertools
import posixpath
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Text, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

# 외래 키가 가리키는 테이블을 메타데이터에 올린다. 없으면 이 모델만 import한 프로세스(워커)의
# flush가 NoReferencedTableError로 실패한다.
import cloze.infra.db.users  # noqa: F401
from cloze.infra.db import Base
from cloze.infra.storage import LocalStorage, source_key

# 사용자가 붙인 이름의 최대 길이. 번호를 붙인 뒤에도 이 길이를 넘지 않는다.
FILENAME_MAX = 255
_EXT_MAX = 16
# 같은 이름을 다른 PDF가 거의 동시에 차지하면 이름을 다시 고른다. 그 횟수의 한도.
_INSERT_TRIES = 5
_FILENAME_INDEX = "uq_documents_owner_id_filename_active"


class DocumentRow(Base):
    __tablename__ = "documents"
    # 같은 사용자가 같은 PDF를 올리면 기존 문서를 쓴다. 삭제 표시한 문서는 빼고 따진다:
    # 지운 뒤 같은 PDF를 올리면 새 문서가 된다(계약 4절).
    __table_args__ = (
        Index(
            "uq_documents_owner_id_sha256_active",
            "owner_id",
            "sha256",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # 내 자료 목록에서 문서를 이름으로 구별하게 한다. 이름이 겹치면 `강의 (1).pdf`처럼
        # 번호를 붙여 저장한다(numbered_filename). 지운 문서의 이름은 다시 쓸 수 있다.
        Index(
            _FILENAME_INDEX,
            "owner_id",
            "filename",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    sha256: Mapped[str] = mapped_column(Text)
    # 사용자가 붙인 이름. 화면 표시용이고 저장 경로에는 쓰지 않는다.
    filename: Mapped[str] = mapped_column(Text)
    page_count: Mapped[int]
    # 나중에 사용자별 저장 용량 한도를 둘 때 쓴다(#28 5번).
    size_bytes: Mapped[int]
    source_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # 보관 기간이 정해지지 않아 비워 둔다(아키텍처 9.1 "보관 기간·자동 삭제").
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


async def find_active_document(
    session: AsyncSession, owner_id: uuid.UUID, sha256: str
) -> DocumentRow | None:
    result = await session.execute(
        select(DocumentRow).where(
            DocumentRow.owner_id == owner_id,
            DocumentRow.sha256 == sha256,
            DocumentRow.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def save_document(
    session: AsyncSession,
    storage: LocalStorage,
    owner_id: uuid.UUID,
    filename: str,
    pdf: bytes,
    page_count: int,
) -> DocumentRow:
    """원본을 저장하고 문서 행을 넣는다. 같은 사용자의 같은 PDF가 있으면 그 문서를 돌려준다.

    내용이 다른데 이름이 같은 문서가 있으면 `강의 (1).pdf`처럼 번호를 붙인 이름으로 넣는다.

    파일을 먼저 쓰고 행을 넣는다. 반대 순서면 "행은 있는데 파일이 없는" 문서가 생길 수 있다.
    호출하는 쪽이 커밋하지 않고 롤백하면 파일만 남는다. 정리 작업(#30)이 지울 예정이고,
    v1에는 정리 작업이 없어 그대로 남는다.

    호출한 쪽은 바로 커밋한다. 같은 PDF를 늦게 올린 요청은 고유 인덱스에서 이 트랜잭션이
    끝나기를 기다리므로, 커밋 전에 긴 작업을 하면 그만큼 그 요청이 연결을 잡고 멈춘다.
    """
    sha256 = hashlib.sha256(pdf).hexdigest()
    existing = await find_active_document(session, owner_id, sha256)
    if existing is not None:
        return existing

    document_id = uuid.uuid4()
    key = source_key(document_id)
    await asyncio.to_thread(storage.put, key, pdf)
    fields = {
        "id": document_id,
        "owner_id": owner_id,
        "sha256": sha256,
        "page_count": page_count,
        "size_bytes": len(pdf),
        "source_key": key,
    }
    error: IntegrityError | None = None
    for _ in range(_INSERT_TRIES):
        name = await _free_filename(session, owner_id, filename)
        try:
            async with session.begin_nested():
                document = DocumentRow(filename=name, **fields)
                session.add(document)
            return document
        except IntegrityError as exc:
            error = exc
        # 고유 인덱스에서 늦은 쪽은 먼저 들어간 쪽의 커밋을 기다린 뒤 여기로 온다.
        # 같은 PDF였다면(#28 4번) 자기 파일을 지우고 그 문서를 쓴다.
        winner = await find_active_document(session, owner_id, sha256)
        if winner is not None:
            await asyncio.to_thread(storage.delete, key)
            return winner
        if _constraint(error) != _FILENAME_INDEX:
            await asyncio.to_thread(storage.delete, key)
            raise error
        # 다른 PDF가 같은 이름을 먼저 차지했다. 이름을 다시 골라 넣는다.
    await asyncio.to_thread(storage.delete, key)
    raise RuntimeError(f"{_INSERT_TRIES}번 시도해도 겹치지 않는 이름을 넣지 못함") from error


def _constraint(error: IntegrityError) -> str | None:
    """위반한 제약 이름. psycopg가 알려 주지 않으면 None."""
    return getattr(getattr(error.orig, "diag", None), "constraint_name", None)


def numbered_filename(filename: str, n: int) -> str:
    """같은 이름이 있을 때 붙일 n번째 이름. `강의.pdf` → `강의 (1).pdf`.

    Windows 탐색기·Chrome 다운로드·Google Drive와 같은 모양이다. 번호는 확장자 앞에 붙이고,
    FILENAME_MAX를 넘으면 번호 앞 이름의 끝을 잘라 확장자와 번호를 남긴다.
    """
    if n == 0:
        return filename
    stem, ext = posixpath.splitext(filename)
    if len(ext) > _EXT_MAX:  # `a.<긴 글자>`는 확장자가 아니라 이름의 일부로 본다
        stem, ext = filename, ""
    suffix = f" ({n})"
    return stem[: FILENAME_MAX - len(suffix) - len(ext)] + suffix + ext


async def _free_filename(session: AsyncSession, owner_id: uuid.UUID, filename: str) -> str:
    """사용자의 삭제하지 않은 문서와 겹치지 않는 이름. 지운 문서의 이름은 다시 쓸 수 있다.

    사용자 한 명의 문서 수는 많지 않아 이름을 모두 읽어 비교한다.
    """
    taken = set(
        await session.scalars(
            select(DocumentRow.filename).where(
                DocumentRow.owner_id == owner_id, DocumentRow.deleted_at.is_(None)
            )
        )
    )
    n = next(n for n in itertools.count() if numbered_filename(filename, n) not in taken)
    return numbered_filename(filename, n)
