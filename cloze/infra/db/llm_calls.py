"""llm_calls 테이블. 필드는 docs/design/data-contract.md 4절 llm_calls 행이다.

Gemini 생성 시도마다 한 행(infra/gemini의 LLMAttempt). 서비스 하루 호출 상한과 운영 지표의
원자료다. 프롬프트·응답 본문은 저장하지 않는다. 커밋은 호출하는 쪽(워커)이 한다.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column

# 외래 키가 가리키는 테이블을 메타데이터에 올린다. 없으면 이 모델만 import한 프로세스(워커)의
# flush가 NoReferencedTableError로 실패한다.
import cloze.infra.db.blank_sets  # noqa: F401
from cloze.infra.db import Base


class LLMCallRow(Base):
    __tablename__ = "llm_calls"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # 세트 삭제 때의 외래 키 검사와 하루 상한 집계(created_at)가 순차 스캔이 되지 않게
    # 인덱스를 둔다. 정리 작업(#30)이 세트를 지우면 set_id만 비운다: 기록까지 지우면
    # 문서를 지우는 것만으로 서비스 전체 하루 비용 상한(오늘 기록 수)이 풀린다.
    set_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("blank_sets.id", ondelete="SET NULL"), index=True
    )
    page_no: Mapped[int | None]  # 분석 호출은 쪽이 없다
    kind: Mapped[str] = mapped_column(Text)  # analyze / select
    attempt: Mapped[int]  # ask_llm 한 번 안의 시도 번호
    model: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)  # ok / invalid / transient / permanent / quota
    latency_ms: Mapped[float]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
