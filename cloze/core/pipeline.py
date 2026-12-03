"""Prepare and build the page results consumed by the worker."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from PIL.Image import Image

from cloze.core.analyze import PRESETS, AskLLM, CountTokens
from cloze.core.analyze import analyze_document as analyze_tokens
from cloze.core.errors import LLMInvalidResponse, LLMPermanentError, LLMQuotaExhausted
from cloze.core.extract import extract_tokens
from cloze.core.extract.render import render_page
from cloze.core.filter import filter_candidates
from cloze.core.gate import GateResult, apply_gate
from cloze.core.models import Blank, BlankStyle, PageCandidates, PageTokens, Policy
from cloze.core.redact import encode_webp, redact
from cloze.core.select.gemini import AskSelectorLLM, RetryFeedback, select_gemini
from cloze.core.select.rule import build_doc_stats, select_rule

logger = logging.getLogger(__name__)


class UnreadablePDFError(ValueError):
    """Too little text was extracted to generate a blank set."""


@dataclass(frozen=True)
class PreparedPage:
    tokens: PageTokens
    image: Image
    has_text: bool


def prepare(pdf: bytes, saved: list[PageTokens] | None = None) -> list[PreparedPage]:
    """Extract text and images, leaving low-text pages available for rendering.

    saved: 같은 추출 버전으로 저장해 둔 토큰(L2). 있으면 추출을 건너뛰고 이미지만 렌더링한다.
    """
    pages = saved if saved is not None else extract_tokens(pdf)
    candidates = filter_candidates(pages, Policy(seed=0))
    readable = [
        _has_readable_text(page, options) for page, options in zip(pages, candidates, strict=True)
    ]
    # Compare as integers to include the exact 80% boundary.
    if 5 * readable.count(False) >= 4 * len(pages):
        raise UnreadablePDFError("unreadable_pdf")
    return [
        PreparedPage(page, render_page(pdf, page.page.page_no), has_text)
        for page, has_text in zip(pages, readable, strict=True)
    ]


def _has_readable_text(page: PageTokens, candidates: PageCandidates) -> bool:
    margins = {item.id for item in candidates.excluded if item.reason == "header_footer"}
    letters = (
        char
        for token in page.tokens
        if token.id not in margins
        for char in token.text
        if char.isalpha()
    )
    # Two letters also cover short Korean labels and one-letter mathematical variables.
    return next(letters, None) is not None and next(letters, None) is not None


type SelectionSource = Literal["gemini", "rule", "none"]
# Gemini를 그만 부른 이유. 하루 한도(LLMQuotaExhausted)는 llm_quota,
# 그 밖의 LLMPermanentError는 llm_unavailable. 세트의 fallback_reason(#148)이 될 값이다.
type FallbackReason = Literal["llm_quota", "llm_unavailable"]


@dataclass(frozen=True)
class PageResult:
    """한 쪽의 결과.

    fallback_reason은 이 쪽을 만들 때 그 세트에서 Gemini를 이미 그만 불렀다면 그 이유다.
    그만 부르기로 한 쪽부터 남은 모든 쪽(글자가 없는 쪽 포함)에 같은 값이 들어가고,
    그 앞의 쪽과 Gemini 없이 돌린 실행(ask_llm_for=None)은 None이다.
    source(selection_source)의 뜻은 바꾸지 않는다.
    """

    page_no: int
    tokens: PageTokens
    blanks: list[Blank]
    image_webp: bytes
    source: SelectionSource
    attempts: int
    survival_ratio: float
    candidates: PageCandidates
    gate: GateResult | None
    fallback_reason: FallbackReason | None = None


async def analyze_document(
    pages: Sequence[PreparedPage], ask_llm: AskLLM, *, count_tokens: CountTokens | None = None
) -> dict[str, str]:
    """Forward the caller's token counter while analyzing already extracted pages."""
    return await analyze_tokens(
        [page.tokens.tokens for page in pages], ask_llm, count_tokens=count_tokens
    )


def _resolved_policy(policy: Policy, analysis: Mapping[str, str] | None) -> Policy:
    if policy.preset != "auto":
        return policy
    value = analysis.get("preset") if analysis else None
    preset = value if value in PRESETS else "concept"
    values = policy.model_dump()
    values.update(preset=preset, include_numbers=policy.include_numbers or preset == "number")
    return Policy.model_validate(values)


async def _try_gemini(
    page: PageTokens,
    candidates: PageCandidates,
    policy: Policy,
    ask: AskSelectorLLM,
    avoid: set[int],
) -> tuple[GateResult | None, int, FallbackReason | None]:
    """Gemini로 한 쪽을 고른다. 세 번째 값은 영구 오류로 Gemini를 그만 부를 때의 이유다."""
    feedback: RetryFeedback | None = None
    previous: Mapping[str, object] | None = None
    attempts = 0

    async def record_response(
        prompt: str, schema: dict[str, object], /, *, seed: int, temperature: float
    ) -> Mapping[str, object]:
        nonlocal previous, attempts
        attempts += 1
        previous = await ask(prompt, schema, seed=seed, temperature=temperature)
        return previous

    for _ in range(2):
        previous = None
        result, reason, stopped = await _gemini_pass(
            page, candidates, policy, record_response, avoid, feedback
        )
        if result is not None or stopped is not None:
            return result, attempts, stopped
        feedback = RetryFeedback(previous_response=dict(previous or {}), reason=reason)
    return None, attempts, None


async def _gemini_pass(
    page: PageTokens,
    candidates: PageCandidates,
    policy: Policy,
    ask: AskSelectorLLM,
    avoid: set[int],
    feedback: RetryFeedback | None,
) -> tuple[GateResult | None, str, FallbackReason | None]:
    try:
        selection = await select_gemini(page, candidates, policy, ask, avoid=avoid, retry=feedback)
    except LLMPermanentError as error:
        _log_permanent_failure(error, page.page.page_no)
        return None, "", _fallback_reason(error)
    except LLMInvalidResponse as error:
        return None, str(error), None
    result = apply_gate(page, candidates, selection, policy)
    if result.passed:
        return result, "", None
    reasons = sorted({item.reason for item in result.rejected})
    return (
        None,
        f"survival_ratio={result.quality['survival_ratio']:.3f}; {', '.join(reasons)}",
        None,
    )


def _fallback_reason(error: LLMPermanentError) -> FallbackReason:
    return "llm_quota" if isinstance(error, LLMQuotaExhausted) else "llm_unavailable"


def _log_permanent_failure(error: LLMPermanentError, page_no: int) -> None:
    """운영 경보 대신 남기는 로그. 세트마다 한 번, Gemini를 그만 부르기로 한 쪽에서 남는다.

    예외 문장은 남기지 않는다. infra는 고정 문장만 넣지만 다른 구현이 응답 본문을 넣을 수 있다.
    하루 한도는 태평양 시간 자정에 저절로 풀리므로 WARNING,
    인증·설정 오류는 사람이 고쳐야 하므로 ERROR.
    """
    if isinstance(error, LLMQuotaExhausted):
        logger.warning("Gemini 하루 한도 소진: %d쪽부터 남은 쪽을 규칙 기반으로 만든다", page_no)
    else:
        logger.error(
            "Gemini 영구 오류(%s): %d쪽부터 남은 쪽을 규칙 기반으로 만든다",
            type(error).__name__,
            page_no,
        )


def _page_result(
    page: PreparedPage,
    candidates: PageCandidates,
    gate: GateResult | None,
    source: SelectionSource,
    attempts: int,
    fallback_reason: FallbackReason | None,
) -> PageResult:
    accepted = gate.blanks if gate is not None and gate.passed else []
    result = redact(page.image, [blank.bbox for blank in accepted])
    blanks = [
        Blank.model_validate(
            {
                **blank.model_dump(exclude={"style"}),
                "style": BlankStyle(
                    font_size_ratio=blank.style.font_size_ratio,
                    font_color=_contrasting_color(color),
                    bg_color=color,
                ),
            }
        )
        for blank, color in zip(accepted, result.colors, strict=True)
    ]
    return PageResult(
        page.tokens.page.page_no,
        page.tokens,
        blanks,
        encode_webp(result.image),
        source if blanks else "none",
        attempts,
        gate.quality["survival_ratio"] if gate is not None else 0.0,
        candidates,
        gate,
        fallback_reason,
    )


def _contrasting_color(background: str) -> str:
    red, green, blue = (int(background[index : index + 2], 16) for index in (1, 3, 5))
    return "#1a1a1a" if 299 * red + 587 * green + 114 * blue >= 128_000 else "#ffffff"


async def build(
    pages: Sequence[PreparedPage],
    policy: Policy,
    ask_llm_for: Callable[[Literal["select"], int], AskSelectorLLM] | None,
    *,
    skip_pages: set[int],
    analysis: Mapping[str, str] | None,
    avoid_ids: dict[int, set[int]],
) -> AsyncIterator[PageResult]:
    """Yield each finished page. Transient failures are left to the worker.

    쪽마다 도는 CPU 작업(선택·가리기·인코딩)은 스레드에서 해서 이벤트 루프를 막지 않는다.
    쪽은 하나씩 처리하므로 같은 이미지·토큰을 두 스레드가 동시에 쓰지 않는다.

    Gemini를 그만 부른 이유는 그 뒤에 나오는 PageResult.fallback_reason으로 알린다.
    async generator는 값을 return할 수 없어서 쪽 결과에 싣는다.
    """
    applied = _resolved_policy(policy, analysis)
    tokens = [page.tokens for page in pages]
    candidates = filter_candidates(tokens, applied)
    stats = build_doc_stats(tokens, candidates)
    stopped: FallbackReason | None = None
    for page, options in zip(pages, candidates, strict=True):
        number = page.tokens.page.page_no
        if number in skip_pages:
            continue
        if not page.has_text:
            yield await asyncio.to_thread(_page_result, page, options, None, "none", 0, stopped)
            continue
        avoid = avoid_ids.get(number, set())
        gate, attempts, stopped = await _select_with_gemini(
            page.tokens, options, applied, ask_llm_for, avoid, stopped
        )
        source: SelectionSource = "gemini"
        if gate is None:
            source = "rule"
            selection = await asyncio.to_thread(
                select_rule, page.tokens, options, applied, avoid, stats
            )
            gate = apply_gate(page.tokens, options, selection, applied)
        yield await asyncio.to_thread(_page_result, page, options, gate, source, attempts, stopped)


async def _select_with_gemini(
    page: PageTokens,
    candidates: PageCandidates,
    policy: Policy,
    ask_llm_for: Callable[[Literal["select"], int], AskSelectorLLM] | None,
    avoid: set[int],
    stopped: FallbackReason | None,
) -> tuple[GateResult | None, int, FallbackReason | None]:
    if ask_llm_for is None or stopped is not None:
        return None, 0, stopped
    return await _try_gemini(
        page, candidates, policy, ask_llm_for("select", page.page.page_no), avoid
    )
