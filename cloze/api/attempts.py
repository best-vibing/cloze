"""답안 제출(데이터 계약 2절 `POST /blank-sets/{id}/attempts`).

판정은 cloze/core/grade.py가 한다. 여기서는 세트를 찾고, 정답을 읽어 넘기고, 시도를 남긴다.
제출에 횟수 제한은 없다. 정답을 본 뒤의 시도는 after_reveal=true로 남긴다
(grading-and-overlay.md 2절).

없는 세트, 남의 세트, 삭제 표시한 문서의 세트는 세트 조회와 같은 not_found다(ADR-006).
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from cloze.api.auth import Db, current_user
from cloze.api.blank_sets import _not_found, _visible
from cloze.api.errors import ApiError
from cloze.core.grade import grade
from cloze.infra.db.attempts import AttemptRow, has_revealed, load_answer_keys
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


@router.post("/blank-sets/{set_id}/attempts", response_model=SubmitOut)
async def submit_attempt(set_id: str, body: SubmitBody, user: User, db: Db) -> SubmitOut:
    try:
        parsed = uuid.UUID(set_id)
    except ValueError:
        raise _not_found() from None
    found = await find_blank_set(db, parsed)
    if found is None or not _visible(found[1], user, f"세트 {parsed}"):
        raise _not_found()
    if found[0].status in ("queued", "running"):
        raise ApiError("not_ready", "아직 빈칸을 만드는 중이에요.")

    keys = await load_answer_keys(db, parsed)
    # 이 세트에 없는 칸 id는 버린다. 채점에도 저장에도 쓰지 않는다.
    answers = {bid: text for bid, text in body.answers.items() if bid in keys}
    grading = grade(answers, keys)
    attempt = AttemptRow(
        set_id=parsed,
        user_id=user.id,
        answers=answers,
        results=grading.results,
        score=grading.score,
        after_reveal=await has_revealed(db, parsed, user.id),
    )
    db.add(attempt)
    await db.commit()
    return SubmitOut(
        attempt_id=attempt.id,
        results=grading.results,
        score=grading.score,
        after_reveal=attempt.after_reveal,
    )
