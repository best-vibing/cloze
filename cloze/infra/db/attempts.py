"""attempts 테이블. 필드는 docs/design/data-contract.md 4절 attempts 행이다.

제출과 정답 공개에 횟수 제한이 없다. 대신 모든 시도를 남기고, 정답을 본 뒤의 시도인지
(`after_reveal`) 적어 처음 풀이와 복습을 나눠 본다(grading-and-overlay.md 2절).
커밋은 호출하는 쪽이 한다.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, exists, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from cloze.core.grade import AnswerKey, BlankType
from cloze.infra.db import Base
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import BlankRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.pages import Owner


class AttemptRow(Base):
    __tablename__ = "attempts"
    # 시도 목록과 after_reveal 판단이 모두 (세트, 사용자)로 찾는다.
    __table_args__ = (Index("ix_attempts_set_id_user_id", "set_id", "user_id"),)

    # ADR-006: 무작위 UUID. API의 attempt_id가 이 값이다.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    set_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("blank_sets.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # blank_id(문자열) → 입력, blank_id → correct / near / wrong
    answers: Mapped[dict[str, str]] = mapped_column(JSONB)
    results: Mapped[dict[str, str]] = mapped_column(JSONB)
    score: Mapped[float] = mapped_column(Float)
    after_reveal: Mapped[bool]
    # 이 시도의 결과 화면에서 처음 정답을 본 시각. 다시 눌러도 바꾸지 않는다.
    revealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


async def load_answer_keys(session: AsyncSession, set_id: uuid.UUID) -> dict[str, AnswerKey]:
    """세트의 모든 빈칸 정답. 키는 blank_id 문자열이다. 채점 API 밖에서 부르지 않는다."""
    result = await session.execute(
        select(
            BlankRow.id,
            BlankRow.answer,
            BlankRow.variants,
            BlankRow.near_variants,
            BlankRow.type,
            BlankRow.answer_group,
        ).where(BlankRow.set_id == set_id)
    )
    keys: dict[str, AnswerKey] = {}
    for row in result:
        blank_type: BlankType = row.type  # gate가 text·number·term 세 값만 쓴다(core/models)
        keys[str(row.id)] = AnswerKey(
            row.answer,
            tuple(row.variants),
            blank_type,
            row.answer_group,
            near_variants=tuple(row.near_variants),
        )
    return keys


async def has_revealed(session: AsyncSession, set_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """이 사용자가 이 세트에서 정답을 본 적이 있는가(어느 시도에서든)."""
    revealed = select(AttemptRow.id).where(
        AttemptRow.set_id == set_id,
        AttemptRow.user_id == user_id,
        AttemptRow.revealed_at.is_not(None),
    )
    return bool(await session.scalar(select(exists(revealed))))


async def list_attempts(
    session: AsyncSession, set_id: uuid.UUID, user_id: uuid.UUID
) -> list[AttemptRow]:
    """이 사용자가 이 세트에 낸 시도. 먼저 낸 것부터."""
    result = await session.execute(
        select(AttemptRow)
        .where(AttemptRow.set_id == set_id, AttemptRow.user_id == user_id)
        .order_by(AttemptRow.submitted_at, AttemptRow.id)
    )
    return list(result.scalars())


async def find_attempt(
    session: AsyncSession, attempt_id: uuid.UUID
) -> tuple[AttemptRow, Owner] | None:
    """시도와, 내보내도 되는지 판단할 정보(시도를 낸 사용자, 문서 삭제 표시). 쿼리 하나."""
    result = await session.execute(
        select(AttemptRow, DocumentRow.deleted_at)
        .join(BlankSetRow, BlankSetRow.id == AttemptRow.set_id)
        .join(DocumentRow, DocumentRow.id == BlankSetRow.document_id)
        .where(AttemptRow.id == attempt_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row[0], Owner(row[0].user_id, row[1])


async def mark_revealed(session: AsyncSession, attempt_id: uuid.UUID) -> None:
    """처음 공개한 시각만 남긴다. 이미 있으면 그대로 둔다(같은 시도에서 다시 눌러도 같다)."""
    await session.execute(
        update(AttemptRow)
        .where(AttemptRow.id == attempt_id, AttemptRow.revealed_at.is_(None))
        .values(revealed_at=func.now())
    )
