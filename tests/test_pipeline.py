import asyncio
import logging
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from google.genai import errors
from PIL import Image

from cloze.config import Settings
from cloze.core import pipeline
from cloze.core.errors import (
    LLMInvalidResponse,
    LLMPermanentError,
    LLMQuotaExhausted,
    LLMTransientError,
)
from cloze.core.models import PageInfo, PageTokens, Policy, Token
from cloze.infra import gemini
from cloze.infra.gemini import GeminiClient


def page_with_text(number: int, text: str) -> PageTokens:
    return PageTokens(
        page=PageInfo(page_no=number, width_pt=100, height_pt=100),
        tokens=[
            Token(
                id=0,
                text=text,
                bbox=(0.1, 0.1, 0.2, 0.2),
                line_id=0,
                font_size=12,
                fontname="Arial",
            )
        ],
    )


def test_prepare_preserves_low_text_pages_and_images(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [page_with_text(1, "인공지능은 데이터를 학습한다"), page_with_text(2, "2")]
    monkeypatch.setattr(pipeline, "extract_tokens", Mock(return_value=pages))
    images = [Image.new("RGB", (2, 2)), Image.new("RGB", (3, 3))]
    render = Mock(side_effect=images)
    monkeypatch.setattr(pipeline, "render_page", render)

    prepared = pipeline.prepare(b"test pdf")

    assert [page.has_text for page in prepared] == [True, False]
    assert [page.tokens for page in prepared] == pages
    assert [page.image for page in prepared] == images
    assert [call.args[1] for call in render.call_args_list] == [1, 2]


def test_prepare_reuses_saved_tokens_without_extracting(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = [page_with_text(1, "인공지능은 데이터를 학습한다")]
    extract = Mock()
    monkeypatch.setattr(pipeline, "extract_tokens", extract)
    monkeypatch.setattr(pipeline, "render_page", Mock(return_value=Image.new("RGB", (2, 2))))

    prepared = pipeline.prepare(b"test pdf", saved)

    extract.assert_not_called()
    assert [page.tokens for page in prepared] == saved


def test_prepare_rejects_exactly_eighty_percent_low_text(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [page_with_text(1, "Readable body")] + [page_with_text(i, str(i)) for i in range(2, 6)]
    monkeypatch.setattr(pipeline, "extract_tokens", Mock(return_value=pages))
    render = Mock()
    monkeypatch.setattr(pipeline, "render_page", render)

    with pytest.raises(pipeline.UnreadablePDFError, match="unreadable_pdf"):
        pipeline.prepare(b"test pdf")

    render.assert_not_called()


def test_prepare_reads_short_korean_fixture() -> None:
    pdf = (Path(__file__).parent / "fixtures" / "korean.pdf").read_bytes()
    assert sum(page.has_text for page in pipeline.prepare(pdf)) >= 4


@pytest.mark.parametrize(
    ("name", "expected_word"), [("sample.pdf", "Gradient"), ("korean.pdf", "인공지능은")]
)
def test_analyze_prepared_pdf_without_live_api(name: str, expected_word: str) -> None:
    pdf = (Path(__file__).parent / "fixtures" / name).read_bytes()
    pages = pipeline.prepare(pdf)
    response = {"doc_type": "강의 슬라이드", "preset": "concept", "reason": "테스트 응답"}
    ask = AsyncMock(return_value=response)

    assert asyncio.run(pipeline.analyze_document(pages, ask)) == response | {"source": "llm"}
    ask.assert_awaited_once()
    call = ask.await_args
    assert call is not None
    assert expected_word in call.args[0]


def test_analyze_prepared_pdf_counts_the_prompt_before_generation() -> None:
    pdf = (Path(__file__).parent / "fixtures" / "sample.pdf").read_bytes()
    pages = pipeline.prepare(pdf)
    count = AsyncMock(return_value=100)

    async def ask(prompt: str, schema: dict[str, object]) -> dict[str, str]:
        count.assert_awaited_once_with(prompt)
        return {"doc_type": "강의 슬라이드", "preset": "concept", "reason": "테스트 응답"}

    result = asyncio.run(pipeline.analyze_document(pages, ask, count_tokens=count))

    assert result["source"] == "llm"


def test_prepare_rejects_document_with_only_repeated_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [page_with_text(i, f"Lecture notes {i}") for i in range(1, 6)]
    for page in pages:
        page.tokens[0].bbox = (0.1, 0.94, 0.3, 0.97)
    monkeypatch.setattr(pipeline, "extract_tokens", Mock(return_value=pages))
    render = Mock()
    monkeypatch.setattr(pipeline, "render_page", render)
    with pytest.raises(pipeline.UnreadablePDFError):
        pipeline.prepare(b"test pdf")
    render.assert_not_called()


def prepared_page(
    number: int, words: tuple[str, ...] = ("physics", "energy"), *, has_text: bool = True
) -> pipeline.PreparedPage:
    tokens = [
        Token(
            id=i,
            text=word,
            bbox=(0.1, 0.1 + 0.15 * i, 0.3, 0.18 + 0.15 * i),
            line_id=i,
            font_size=12,
            fontname="Arial",
        )
        for i, word in enumerate(words)
    ]
    page = PageTokens(page=PageInfo(page_no=number, width_pt=100, height_pt=100), tokens=tokens)
    return pipeline.PreparedPage(page, Image.new("RGB", (100, 100), "white"), has_text)


@pytest.mark.parametrize(
    ("outcomes", "expected", "attempts"),
    [
        ([{"blanks": [{"token_ids": [0], "type": "term"}]}], "gemini", 1),
        (
            [LLMInvalidResponse("bad schema"), {"blanks": [{"token_ids": [0], "type": "term"}]}],
            "gemini",
            2,
        ),
        ([LLMInvalidResponse("one"), LLMInvalidResponse("two")], "rule", 2),
        ([LLMPermanentError("unavailable")], "rule", 1),
    ],
)
def test_build_selection_paths(outcomes: list[object], expected: str, attempts: int) -> None:
    ask = AsyncMock(side_effect=outcomes)
    factory = Mock(return_value=ask)

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [prepared_page(1)],
                Policy(preset="concept", seed=2, density=50),
                factory,
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    (result,) = asyncio.run(run())
    assert result.source == expected
    assert result.attempts == ask.await_count == attempts
    assert len(result.blanks) == 1
    assert result.image_webp.startswith(b"RIFF")
    if attempts == 2:
        assert "재시도" in ask.await_args_list[1].args[0]


@pytest.mark.parametrize("name", ["redact", "encode_webp", "select_rule"])
def test_build_keeps_event_loop_running_during_cpu_work(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """쪽별 CPU 작업이 이벤트 루프를 막으면 같은 루프의 다른 코루틴(여기서는 시계)이 멈춘다."""
    original = getattr(pipeline, name)

    def slow(*args: object, **kwargs: object) -> object:
        time.sleep(0.1)
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline, name, slow)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    async def run() -> list[pipeline.PageResult]:
        task = asyncio.create_task(ticker())
        try:
            return [
                result
                async for result in pipeline.build(
                    [prepared_page(1)],
                    Policy(preset="concept", seed=2, density=50),
                    None,
                    skip_pages=set(),
                    analysis=None,
                    avoid_ids={},
                )
            ]
        finally:
            task.cancel()

    (result,) = asyncio.run(run())
    assert result.image_webp.startswith(b"RIFF")
    assert ticks >= 5


@pytest.mark.parametrize("failure", [LLMPermanentError, LLMQuotaExhausted])
def test_build_after_permanent_error_skips_completed_and_keeps_low_text_pages(
    failure: type[LLMPermanentError],
) -> None:
    ask = AsyncMock(side_effect=failure("unavailable"))
    factory = Mock(return_value=ask)

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [
                    prepared_page(1, ("molecular", "theory")),
                    prepared_page(2),
                    prepared_page(3, ("short", "line"), has_text=False),
                    prepared_page(4, ("velocity", "momentum")),
                    prepared_page(5, ("acceleration",) * 4),
                ],
                Policy(seed=2, density=50),
                factory,
                skip_pages={1},
                analysis=None,
                avoid_ids={},
            )
        ]

    results = asyncio.run(run())
    factory.assert_called_once_with("select", 2)
    assert [(p.page_no, p.source, p.attempts) for p in results] == [
        (2, "rule", 1),
        (3, "none", 0),
        (4, "rule", 0),
        (5, "none", 0),
    ]


@pytest.mark.parametrize(
    ("failure", "level", "kind"),
    [
        (LLMQuotaExhausted, logging.WARNING, "하루 한도"),
        (LLMPermanentError, logging.ERROR, "LLMPermanentError"),
    ],
)
def test_build_logs_permanent_error_once_without_error_text(
    caplog: pytest.LogCaptureFixture, failure: type[LLMPermanentError], level: int, kind: str
) -> None:
    ask = AsyncMock(side_effect=failure("response body with secret"))

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [
                    prepared_page(1, ("short", "line"), has_text=False),
                    prepared_page(2, ("molecular", "theory")),
                    prepared_page(3, ("velocity", "momentum")),
                ],
                Policy(seed=2, density=50),
                Mock(return_value=ask),
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    with caplog.at_level(logging.INFO, logger="cloze.core.pipeline"):
        asyncio.run(run())

    ask.assert_awaited_once()
    (record,) = [r for r in caplog.records if r.name == "cloze.core.pipeline"]
    assert record.levelno == level
    assert kind in record.getMessage()
    assert "2쪽부터" in record.getMessage()
    assert "secret" not in caplog.text


SELECTION = {"blanks": [{"token_ids": [0], "type": "term"}]}


@pytest.mark.parametrize(
    ("second_page", "reason"),
    [
        (LLMQuotaExhausted("quota"), "llm_quota"),
        (LLMPermanentError("auth"), "llm_unavailable"),
        (SELECTION, None),
    ],
)
def test_build_reports_why_gemini_stopped(second_page: object, reason: str | None) -> None:
    """그만 부른 쪽부터(글자 없는 쪽 포함) 이유가 실리고, 그 앞 쪽과 정상 세트는 None이다."""
    ask = AsyncMock(side_effect=[SELECTION, second_page, SELECTION])

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [
                    prepared_page(1),
                    prepared_page(2, ("molecular", "theory")),
                    prepared_page(3, ("short", "line"), has_text=False),
                    prepared_page(4, ("velocity", "momentum")),
                ],
                Policy(seed=2, density=50),
                Mock(return_value=ask),
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    results = asyncio.run(run())
    assert [(p.page_no, p.fallback_reason) for p in results] == [
        (1, None),
        (2, reason),
        (3, reason),
        (4, reason),
    ]
    expected_source = "gemini" if reason is None else "rule"
    assert [p.source for p in results] == ["gemini", expected_source, "none", expected_source]


def test_build_without_gemini_has_no_fallback_reason() -> None:
    """Gemini 없이 돌린 실행(--rule-only)은 대신 간 것이 아니므로 이유가 없다."""

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [prepared_page(1)],
                Policy(seed=2, density=50),
                None,
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    (result,) = asyncio.run(run())
    assert result.source == "rule"
    assert result.fallback_reason is None


@pytest.mark.usefixtures("isolated_environment")
def test_quota_hit_during_analysis_reaches_page_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """자동 분석이 하루 한도에 걸리면 플래그로 쪽 선택은 Gemini에 닿지 않고 llm_quota가 된다."""
    monkeypatch.setattr(gemini, "_rate_limit_delay", AsyncMock())
    details = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}],
        }
    ]
    transport = MagicMock()
    transport.generate = AsyncMock(
        side_effect=[errors.APIError(429, {"error": {"code": 429, "details": details}})]
    )
    client = GeminiClient(Settings(), transport=transport)
    pages = [
        prepared_page(1, ("mitochondria", "respiration", "membrane", "cytoplasm", "ribosome")),
        prepared_page(2, ("velocity", "momentum")),
    ]

    async def run() -> tuple[dict[str, str], list[pipeline.PageResult]]:
        analysis = await pipeline.analyze_document(pages, client.ask_llm)
        results = [
            result
            async for result in pipeline.build(
                pages,
                Policy(preset="auto", seed=2, density=50),
                Mock(return_value=client.ask_llm),
                skip_pages=set(),
                analysis=analysis,
                avoid_ids={},
            )
        ]
        return analysis, results

    analysis, results = asyncio.run(run())
    assert analysis["source"] == "default"
    assert "Quota" not in analysis["reason"]
    assert transport.generate.await_count == 1
    assert [(p.source, p.fallback_reason) for p in results] == [
        ("rule", "llm_quota"),
        ("rule", "llm_quota"),
    ]


def test_build_propagates_transient_error_for_worker_retry() -> None:
    ask = AsyncMock(side_effect=LLMTransientError("try later"))

    async def run() -> None:
        async for _ in pipeline.build(
            [prepared_page(1)],
            Policy(seed=1, density=50),
            Mock(return_value=ask),
            skip_pages=set(),
            analysis=None,
            avoid_ids={},
        ):
            pytest.fail("a transient error should not emit a page")

    with pytest.raises(LLMTransientError, match="try later"):
        asyncio.run(run())
    ask.assert_awaited_once()


def test_build_retries_a_selection_with_an_exposed_answer() -> None:
    ask = AsyncMock(
        side_effect=[
            {"blanks": [{"token_ids": [0], "type": "term"}]},
            {"blanks": [{"token_ids": [4], "type": "term"}]},
        ]
    )

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [prepared_page(1, ("physics", "physics", "physics", "physics", "energy"))],
                Policy(seed=1, density=20),
                Mock(return_value=ask),
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    (result,) = asyncio.run(run())
    assert result.source == "gemini"
    assert result.attempts == 2
    assert [blank.answer for blank in result.blanks] == ["energy"]
    retry_prompt = ask.await_args_list[1].args[0]
    assert "answer_exposed" in retry_prompt
    assert "token_ids" in retry_prompt


def test_build_retry_asks_gemini_with_the_next_seed() -> None:
    # 가짜 ask_llm이 seed를 기록한다. 두 번 다 거절되면 규칙 선택기로 넘어간다(#135).
    seeds: list[int] = []

    async def ask(
        prompt: str, schema: dict[str, object], /, *, seed: int, temperature: float
    ) -> dict[str, object]:
        seeds.append(seed)
        raise LLMInvalidResponse("bad schema")

    async def run() -> list[pipeline.PageResult]:
        return [
            result
            async for result in pipeline.build(
                [prepared_page(1)],
                Policy(preset="concept", seed=7, density=50),
                Mock(return_value=ask),
                skip_pages=set(),
                analysis=None,
                avoid_ids={},
            )
        ]

    assert [result.source for result in asyncio.run(run())] == ["rule"]
    assert [result.source for result in asyncio.run(run())] == ["rule"]
    assert seeds == [7, 8, 7, 8]
