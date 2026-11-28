"""세트 하나 처리(#52). 신뢰성 설계 1.1·3절의 규칙을 그대로 따른다.

- 시작할 때 run_count를 올리고 바로 커밋한다. 상한을 넘으면 처리하지 않고 끝낸다(독 메시지 차단).
- 쪽 하나가 끝날 때마다 그 쪽의 결과를 한 트랜잭션으로 커밋한다. 재실행하면 끝난 쪽은 건너뛴다.
- 예외를 밖으로 던지는 경우는 상한 전의 일시적 오류뿐이다(미들웨어가 다시 실행한다).
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.core.analyze import PRESETS
from cloze.core.errors import LLMTransientError
from cloze.core.extract import EXTRACT_VERSION
from cloze.core.models import Policy
from cloze.core.pipeline import PageResult, PreparedPage, UnreadablePDFError, build, prepare
from cloze.core.pipeline import analyze_document as analyze
from cloze.core.redact import encode_webp
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import save_page_blanks
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.llm_calls import LLMCallRow
from cloze.infra.db.pages import BlankSetPageRow, PageRow
from cloze.infra.gemini import LLMAttempt
from cloze.infra.storage import LocalStorage, page_keys, redacted_key

# [가설] 첫 실행 + 재시도 2 + 재배달 여유 1(신뢰성 설계 1.1의 2번).
MAX_RUNS = 4
FINAL = ("done", "partial", "failed")

type Sessions = async_sessionmaker[AsyncSession]


# GeminiClient.ask_llm 모양. 테스트는 가짜를 넣는다.
type AskLLM = Callable[..., Awaitable[dict[str, Any]]]


async def run_set(
    set_id: uuid.UUID, sessions: Sessions, storage: LocalStorage, ask_llm: AskLLM
) -> None:
    async with sessions() as session:
        blank_set = await session.get(BlankSetRow, set_id, with_for_update=True)
        if blank_set is None or blank_set.status in FINAL:
            return
        blank_set.run_count += 1
        if blank_set.run_count > MAX_RUNS:
            await _give_up(session, set_id)
            await session.commit()
            return
        blank_set.status = "running"
        blank_set.extract_version = EXTRACT_VERSION
        runs = blank_set.run_count
        document = await session.get_one(DocumentRow, blank_set.document_id)
        # 무거운 처리 전에 커밋한다. 커밋 전에 죽으면 횟수가 오르지 않아 상한이 동작하지 않는다.
        await session.commit()

    calls: list[LLMCallRow] = []
    try:
        await _process(set_id, blank_set, document, sessions, storage, ask_llm, calls)
    except LLMTransientError:
        if runs < MAX_RUNS:
            raise
        async with sessions() as session:
            await _give_up(session, set_id)
            await session.commit()
    finally:
        if calls:  # 예외로 끝난 실행의 호출도 요청 한도에 들어간다
            async with sessions() as session:
                session.add_all(calls)
                await session.commit()


async def _process(
    set_id: uuid.UUID,
    blank_set: BlankSetRow,
    document: DocumentRow,
    sessions: Sessions,
    storage: LocalStorage,
    ask_llm: AskLLM,
    calls: list[LLMCallRow],
) -> None:
    pdf = await asyncio.to_thread(storage.read, document.source_key)
    try:
        pages = await asyncio.to_thread(prepare, pdf)
    except UnreadablePDFError:
        async with sessions() as session:
            await _finish(session, set_id, "failed", "unreadable_pdf")
            await session.commit()
        return

    def asker(kind: Literal["analyze", "select"], page_no: int | None) -> AskLLM:
        def record(attempt: LLMAttempt) -> None:
            calls.append(LLMCallRow(set_id=set_id, page_no=page_no, kind=kind, **vars(attempt)))

        async def ask(prompt: str, schema: dict[str, Any], /, **kwargs: Any) -> dict[str, Any]:
            return await ask_llm(prompt, schema, on_attempt=record, **kwargs)

        return ask

    analysis = blank_set.analysis
    if blank_set.preset_requested == "auto" and analysis is None:
        # 재실행 때 다시 부르면 LLM 결과가 달라져 쪽마다 방식이 섞일 수 있다(3절 7번).
        analysis = await analyze(pages, asker("analyze", None))
        async with sessions() as session:
            preset = analysis.get("preset")
            applied = preset if preset in PRESETS else "concept"
            await session.execute(
                update(BlankSetRow)
                .where(BlankSetRow.id == set_id)
                .values(analysis=analysis, preset_applied=applied)
            )
            session.add_all(calls)
            calls.clear()
            await session.commit()
    elif blank_set.preset_requested != "auto":
        analysis = None

    async with sessions() as session:
        done = await session.scalars(
            select(BlankSetPageRow.page_no).where(BlankSetPageRow.set_id == set_id)
        )
        skip = set(done)
    policy = Policy(preset=blank_set.preset_requested, seed=blank_set.seed)  # type: ignore[arg-type]
    by_no = {page.tokens.page.page_no: page for page in pages}
    results = build(pages, policy, asker, skip_pages=skip, analysis=analysis, avoid_ids={})
    async for result in results:
        async with sessions() as session:
            deleted = await session.scalar(
                select(DocumentRow.deleted_at).where(DocumentRow.id == document.id)
            )
            if deleted is not None:
                await _finish(session, set_id, "failed", "document_deleted")
                await session.commit()
                return
            await _save_page(session, storage, set_id, document.id, result, by_no[result.page_no])
            session.add_all(calls)
            calls.clear()
            await session.commit()

    async with sessions() as session:
        await _finish(session, set_id, "done")
        await session.commit()


async def _save_page(
    session: AsyncSession,
    storage: LocalStorage,
    set_id: uuid.UUID,
    document_id: uuid.UUID,
    result: PageResult,
    page: PreparedPage,
) -> None:
    """한 쪽의 파일·pages·빈칸·blank_set_pages·진행률. 같은 쪽을 두 번 저장해도 결과가 같다."""
    number = result.page_no
    image_key, tokens_key = page_keys(document_id, number, EXTRACT_VERSION)
    redacted = redacted_key(document_id, set_id, number)
    tokens = page.tokens.model_dump_json().encode()
    await asyncio.to_thread(storage.put, image_key, encode_webp(page.image))
    await asyncio.to_thread(storage.put, tokens_key, tokens)
    await asyncio.to_thread(storage.put, redacted, result.image_webp)
    info = page.tokens.page
    await session.execute(
        insert(PageRow)
        .values(
            document_id=document_id,
            page_no=number,
            extract_version=EXTRACT_VERSION,
            width_pt=info.width_pt,
            height_pt=info.height_pt,
            source=info.source,
            image_key=image_key,
            tokens_key=tokens_key,
        )
        .on_conflict_do_nothing()
    )
    await save_page_blanks(session, set_id, number, result.blanks)
    await session.merge(
        BlankSetPageRow(
            set_id=set_id,
            page_no=number,
            image_key=redacted,
            selection_source=result.source,
            quality={"survival_ratio": result.survival_ratio, "attempts": result.attempts},
        )
    )
    await session.flush()
    finished = select(func.count()).where(BlankSetPageRow.set_id == set_id).scalar_subquery()
    # 두 실행이 겹쳐도 진행률이 뒤로 가지 않게 큰 값을 남긴다.
    await session.execute(
        update(BlankSetRow)
        .where(BlankSetRow.id == set_id)
        .values(progress_done=func.greatest(BlankSetRow.progress_done, finished))
    )


async def _give_up(session: AsyncSession, set_id: uuid.UUID) -> None:
    """실행 횟수 상한. 끝난 쪽이 있으면 그 쪽만이라도 풀 수 있게 partial로 남긴다."""
    finished = await session.scalar(select(func.count()).where(BlankSetPageRow.set_id == set_id))
    if finished:
        await _finish(session, set_id, "partial")
    else:
        await _finish(session, set_id, "failed", "processing_failed")


async def _finish(
    session: AsyncSession, set_id: uuid.UUID, status: str, code: str | None = None
) -> None:
    # 메시지는 비워 둔다. 조회 API가 코드별 기본 문장을 채운다(#127).
    await session.execute(
        update(BlankSetRow)
        .where(BlankSetRow.id == set_id)
        .values(status=status, error_code=code, finished_at=func.clock_timestamp())
    )
