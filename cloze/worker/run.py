"""세트 하나 처리(#52). 신뢰성 설계 1.1·3절의 규칙을 그대로 따른다.

- 시작할 때 run_count를 올리고 바로 커밋한다. 상한을 넘으면 처리하지 않고 끝낸다(독 메시지 차단).
- 쪽 하나가 끝날 때마다 그 쪽의 결과를 한 트랜잭션으로 커밋한다. 재실행하면 끝난 쪽은 건너뛴다.
- 상한 전의 오류는 밖으로 던져 미들웨어가 다시 실행하게 한다. 마지막 실행의 오류는 던지지 않고
  끝난 쪽이 있으면 partial, 없으면 failed로 끝낸다. 다시 해도 같은 오류(원본 없음)는 바로 끝낸다.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.core.analyze import PRESETS
from cloze.core.extract import EXTRACT_VERSION
from cloze.core.models import PageTokens, Policy
from cloze.core.pipeline import PageResult, PreparedPage, UnreadablePDFError, build, prepare
from cloze.core.pipeline import analyze_document as analyze
from cloze.core.redact import encode_webp
from cloze.core.select.gemini import PROMPT_VERSION
from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import BlankRow, save_page_blanks
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.llm_calls import LLMCallRow
from cloze.infra.db.pages import BlankSetPageRow, PageRow
from cloze.infra.gemini import LLMAttempt
from cloze.infra.storage import LocalStorage, page_keys, redacted_key

logger = logging.getLogger(__name__)

# [가설] 첫 실행 + 재시도 2 + 재배달 여유 1(신뢰성 설계 1.1의 2번).
MAX_RUNS = 4
FINAL = ("done", "partial", "failed")

type Sessions = async_sessionmaker[AsyncSession]


# GeminiClient.ask_llm 모양. 테스트는 가짜를 넣는다.
type AskLLM = Callable[..., Awaitable[dict[str, Any]]]


async def run_set(
    set_id: uuid.UUID,
    sessions: Sessions,
    storage: LocalStorage,
    ask_llm: AskLLM,
    *,
    model: str | None = None,
) -> None:
    async with sessions() as session:
        blank_set = await session.get(BlankSetRow, set_id, with_for_update=True)
        if blank_set is None or blank_set.status in FINAL:
            return
        blank_set.run_count += 1
        document = await session.get_one(DocumentRow, blank_set.document_id)
        if blank_set.run_count > MAX_RUNS:
            await _give_up(session, set_id)
            await session.commit()
            return
        if document.deleted_at is not None:  # 3절 6번: 처리 전에도 본다
            await _finish(session, set_id, "failed", "document_deleted")
            await session.commit()
            return
        blank_set.status = "running"
        blank_set.extract_version = EXTRACT_VERSION
        blank_set.model = model
        blank_set.prompt_version = PROMPT_VERSION
        if blank_set.preset_requested != "auto":
            # 계약상 null은 "분석 전에 끝남"뿐이다. 직접 고른 방식은 그대로 적용한 방식이다.
            blank_set.preset_applied = blank_set.preset_requested
        runs = blank_set.run_count
        # 무거운 처리 전에 커밋한다. 커밋 전에 죽으면 횟수가 오르지 않아 상한이 동작하지 않는다.
        await session.commit()

    calls: list[LLMCallRow] = []
    try:
        await _process(set_id, blank_set, document, sessions, storage, ask_llm, calls)
    except Exception:
        if runs < MAX_RUNS:
            raise  # 미들웨어가 다시 실행한다
        logger.exception("세트 %s 마지막 실행 실패", set_id)
        async with sessions() as session:
            await _give_up(session, set_id)
            await session.commit()
    finally:
        if calls:  # 예외로 끝난 실행의 호출도 요청 한도에 들어간다
            # 시간 초과로 작업이 취소돼도 기록은 끝까지 저장한다.
            await asyncio.shield(_save_calls(sessions, calls))


async def _save_calls(sessions: Sessions, calls: list[LLMCallRow]) -> None:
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
    try:
        pdf = await asyncio.to_thread(storage.read, document.source_key)
    except FileNotFoundError:
        # 다시 해도 같다. 정리 작업이 삭제된 문서의 원본을 먼저 지운 경우가 대부분이다.
        async with sessions() as session:
            deleted = await _document_deleted(session, document.id)
            code = "document_deleted" if deleted else "processing_failed"
            await _finish(session, set_id, "failed", code)
            await session.commit()
        return
    saved = await _saved_tokens(sessions, storage, document)
    try:
        pages = await asyncio.to_thread(prepare, pdf, saved)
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
    avoid = await _avoid_ids(sessions, blank_set)
    results = build(pages, policy, asker, skip_pages=skip, analysis=analysis, avoid_ids=avoid)
    async for result in results:
        async with sessions() as session:
            # 재배달로 두 실행이 겹쳐도 같은 세트의 쪽 저장은 한 번에 하나씩 한다. merge(조회 후
            # 넣기)와 빈칸 지우고 다시 넣기가 고유 키에 걸리지 않게 한다.
            await session.get(BlankSetRow, set_id, with_for_update=True)
            if await _document_deleted(session, document.id):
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


async def _saved_tokens(
    sessions: Sessions, storage: LocalStorage, document: DocumentRow
) -> list[PageTokens] | None:
    """L2: 같은 추출 버전으로 모든 쪽의 토큰이 저장돼 있으면 다시 추출하지 않는다.

    이미지는 다시 렌더링한다. 저장본은 손실 webp라 다시 쓰면 두 번 압축되고, 실측에서
    디코딩이 렌더링보다 빠르지도 않았다. 오래 걸리는 쪽은 추출이다(긴 논문 23초).
    """
    async with sessions() as session:
        keys = list(
            await session.scalars(
                select(PageRow.tokens_key)
                .where(
                    PageRow.document_id == document.id, PageRow.extract_version == EXTRACT_VERSION
                )
                .order_by(PageRow.page_no)
            )
        )
    if len(keys) != document.page_count:  # 일부만 저장됐으면 처음부터 추출한다
        return None
    try:
        return [
            PageTokens.model_validate_json(await asyncio.to_thread(storage.read, key))
            for key in keys
        ]
    except FileNotFoundError:
        return None


async def _avoid_ids(sessions: Sessions, blank_set: BlankSetRow) -> dict[int, set[int]]:
    """다시 만들기(#54): 같은 문서의 먼저 만든 세트가 쓴 token id를 쪽별로 모은다.

    token id는 추출 버전 안에서만 같은 글자를 가리키므로 같은 버전의 세트만 본다.
    나중에 만든 세트는 빼서, 재실행 사이에 다른 세트가 끝나도 피할 목록이 바뀌지 않게 한다.
    """
    async with sessions() as session:
        rows = await session.execute(
            select(BlankRow.page_no, BlankRow.token_ids)
            .join(BlankSetRow, BlankSetRow.id == BlankRow.set_id)
            .where(
                BlankSetRow.document_id == blank_set.document_id,
                BlankSetRow.extract_version == EXTRACT_VERSION,
                BlankSetRow.created_at < blank_set.created_at,
            )
        )
    avoid: dict[int, set[int]] = {}
    for page_no, token_ids in rows:
        avoid.setdefault(page_no, set()).update(token_ids)
    return avoid


async def _document_deleted(session: AsyncSession, document_id: uuid.UUID) -> bool:
    deleted = await session.scalar(
        select(DocumentRow.deleted_at).where(DocumentRow.id == document_id)
    )
    return deleted is not None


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
    await asyncio.to_thread(storage.put, redacted, result.image_webp)
    # 원본 쪽 파일과 pages 행은 문서·추출 버전마다 하나다. 다른 세트가 이미 저장했으면 건너뛴다.
    saved = await session.get(PageRow, (document_id, number, EXTRACT_VERSION))
    if saved is None:
        tokens = page.tokens.model_dump_json().encode()
        await asyncio.to_thread(storage.put, image_key, encode_webp(page.image))
        await asyncio.to_thread(storage.put, tokens_key, tokens)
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
