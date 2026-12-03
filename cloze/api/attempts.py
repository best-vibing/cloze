"""답안 제출·시도 목록·정답 공개(데이터 계약 2절).

- `POST /blank-sets/{id}/attempts`: 채점하고 시도를 남긴다.
- `GET /blank-sets/{id}/attempts`: 내 시도 목록(처음 풀이와 복습을 나눠 볼 때).
- `POST /attempts/{id}/reveal`: 그 시도에 공개 시각을 남기고 정답을 준다.

판정은 cloze/core/grade.py가 한다. 제출과 공개에 횟수 제한은 없다. 정답을 본 뒤의 시도는
after_reveal=true로 남긴다(grading-and-overlay.md 2절).

없는 것, 남의 것, 삭제 표시한 문서의 것은 세트 조회와 같은 not_found다(ADR-006).
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from cloze.api.auth import Db, current_user
from cloze.api.blank_sets import _not_found, _visible
from cloze.api.errors import ApiError
from cloze.core.grade import grade
from cloze.infra.db.attempts import (
    AttemptRow,
    find_attempt,
    has_revealed,
    list_attempts,
    load_answer_keys,
    mark_revealed,
)
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.pages import find_blank_set
from cloze.infra.db.users import UserRow

router = APIRouter()

User = Annotated[UserRow, Depends(current_user)]

# 아주 긴 입력이 채점(편집 거리)과 DB에 그대로 들어가지 않게 한다. 넘으면 422 invalid_request.
# 정답은 PDF의 한 어절~짧은 구라 200자면 충분하다. 칸 수는 30쪽 × 쪽당 빈칸보다 넉넉히 둔다.
MAX_ANSWER_LEN = 200
MAX_ANSWERS = 2000


class SubmitBody(BaseModel):
    # blank_id → 입력. 빠진 칸은 빈 입력으로 채점한다(core.grade.grade).
    answers: dict[str, Annotated[str, Field(max_length=MAX_ANSWER_LEN)]] = Field(
        max_length=MAX_ANSWERS
    )


class SubmitOut(BaseModel):
    attempt_id: uuid.UUID
    results: dict[str, Literal["correct", "near", "wrong"]]
    score: float
    after_reveal: bool


class AttemptOut(BaseModel):
    attempt_id: uuid.UUID
    submitted_at: datetime
    score: float
    after_reveal: bool
    revealed_at: datetime | None


class RevealOut(BaseModel):
    answers: dict[str, str]


def _parse(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise _not_found() from None  # 모양이 틀린 ID도 없는 것과 같게 답한다


async def _my_set(db: Db, set_id: str, user: UserRow) -> BlankSetRow:
    parsed = _parse(set_id)
    found = await find_blank_set(db, parsed)
    if found is None or not _visible(found[1], user, f"세트 {parsed}"):
        raise _not_found()
    return found[0]


@router.post("/blank-sets/{set_id}/attempts", response_model=SubmitOut)
async def submit_attempt(set_id: str, body: SubmitBody, user: User, db: Db) -> SubmitOut:
    blank_set = await _my_set(db, set_id, user)
    if blank_set.status in ("queued", "running"):
        raise ApiError("not_ready", "아직 빈칸을 만드는 중이에요.")

    keys = await load_answer_keys(db, blank_set.id)
    # 이 세트에 없는 칸 id는 버린다. 채점에도 저장에도 쓰지 않는다.
    answers = {bid: text for bid, text in body.answers.items() if bid in keys}
    grading = grade(answers, keys)
    attempt = AttemptRow(
        set_id=blank_set.id,
        user_id=user.id,
        answers=answers,
        results=grading.results,
        score=grading.score,
        after_reveal=await has_revealed(db, blank_set.id, user.id),
    )
    db.add(attempt)
    await db.commit()
    return SubmitOut(
        attempt_id=attempt.id,
        results=grading.results,
        score=grading.score,
        after_reveal=attempt.after_reveal,
    )


@router.get("/blank-sets/{set_id}/attempts", response_model=list[AttemptOut])
async def get_attempts(set_id: str, user: User, db: Db) -> list[AttemptOut]:
    blank_set = await _my_set(db, set_id, user)
    return [
        AttemptOut(
            attempt_id=row.id,
            submitted_at=row.submitted_at,
            score=row.score,
            after_reveal=row.after_reveal,
            revealed_at=row.revealed_at,
        )
        for row in await list_attempts(db, blank_set.id, user.id)
    ]


@router.post("/attempts/{attempt_id}/reveal", response_model=RevealOut)
async def reveal_answers(attempt_id: str, user: User, db: Db) -> RevealOut:
    parsed = _parse(attempt_id)
    found = await find_attempt(db, parsed)
    if found is None or not _visible(found[1], user, f"시도 {parsed}"):
        raise _not_found()
    await mark_revealed(db, parsed)
    keys = await load_answer_keys(db, found[0].set_id)
    await db.commit()
    return RevealOut(answers={bid: key.answer for bid, key in keys.items()})
