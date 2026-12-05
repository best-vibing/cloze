"""pipeline --dump-stages로 저장한 페이지 결과를 읽고 서로 맞는지 검증한다."""

import json
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, Field

from cloze.core.extract import EXTRACT_VERSION
from cloze.core.models import SCHEMA_VERSION, Blank, PageCandidates, PageTokens, Policy
from cloze.core.pipeline import SelectionSource


class _PipelineQuality(BaseModel):
    survival_ratio: float = Field(ge=0, le=1)


class _PipelineSelection(BaseModel):
    source: SelectionSource
    quality: _PipelineQuality


class _PipelineRun(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    page_count: int = Field(gt=0)
    source_name: str | None = Field(default=None, min_length=1)


class PipelinePage(PageTokens):
    schema_version: int
    extract_version: int
    blanks: list[Blank]
    selection: _PipelineSelection
    run: _PipelineRun | None = None


type LoadedPage = tuple[PipelinePage, PageCandidates, Policy]


def load_pipeline_document(directory: str, name: str, density: float | None) -> list[LoadedPage]:
    paths = sorted(
        p for p in Path(directory).glob("page_*.json") if not p.name.endswith(".stages.json")
    )
    if not paths:
        raise ValueError(f"{directory}: 페이지 결과가 없다")
    loaded = [_load_pipeline_page(path) for path in paths]
    policy = loaded[0][2]
    if (density is not None and policy.density != density) or any(
        saved != policy for _, _, saved in loaded
    ):
        raise ValueError(f"{directory}: --density 또는 페이지별 실행 정책이 일치하지 않는다")
    _check_pipeline_run(directory, name, [page for page, _, _ in loaded])
    return loaded


def _load_pipeline_page(path: Path) -> LoadedPage:
    page = PipelinePage.model_validate_json(path.read_bytes())
    if page.schema_version != SCHEMA_VERSION or page.extract_version != EXTRACT_VERSION:
        raise ValueError(f"{path}: 지원하지 않는 파이프라인 결과 버전")
    candidates, policy = _load_pipeline_stage(path, page)
    _check_pipeline_blanks(path, page)
    return page, candidates, policy


def _load_pipeline_stage(path: Path, page: PipelinePage) -> tuple[PageCandidates, Policy]:
    stages_path = path.with_suffix(".stages.json")
    if not stages_path.is_file():
        raise ValueError(f"{path}: pipeline --dump-stages의 단계별 JSON이 필요하다")
    stage = json.loads(stages_path.read_bytes())
    if not _has_run_info(stage, page):
        raise ValueError(
            f"{stages_path}: 실행 정보가 없다. 최신 pipeline --dump-stages로 다시 실행한다"
        )
    if _PipelineRun.model_validate(stage["run"]) != page.run:
        raise ValueError(f"{path}: 페이지와 단계별 JSON의 실행 정보가 일치하지 않는다")
    policy = Policy.model_validate(stage["policy"])
    candidates = PageCandidates.model_validate(stage.get("filter"))
    _check_pipeline_image(path, page.page.page_no, candidates, stage["webp_sha256"])
    return candidates, policy


def _has_run_info(stage: object, page: PipelinePage) -> bool:
    return (
        isinstance(stage, dict)
        and {"policy", "run", "webp_sha256"} <= stage.keys()
        and page.run is not None
        and page.run.source_name is not None
    )


def _check_pipeline_image(
    path: Path, page_no: int, candidates: PageCandidates, image_hash: object
) -> None:
    image = path.with_suffix(".webp")
    if candidates.page_no != page_no or not image.is_file():
        raise ValueError(f"{path}: 같은 쪽의 필터 결과와 가림 이미지가 필요하다")
    if sha256(image.read_bytes()).hexdigest() != image_hash:
        raise ValueError(f"{path}: 가림 이미지가 단계별 JSON의 이미지와 일치하지 않는다")


def _check_pipeline_blanks(path: Path, page: PipelinePage) -> None:
    token_ids = {token.id for token in page.tokens}
    if any(not token_ids.issuperset(blank.token_ids) for blank in page.blanks):
        raise ValueError(f"{path}: 빈칸에 없는 토큰 ID가 있다")
    orders = {blank.order for blank in page.blanks}
    if orders != set(range(len(page.blanks))):
        raise ValueError(f"{path}: 빈칸 순서는 0부터 연속해야 한다")
    if bool(page.blanks) != (page.selection.source != "none"):
        raise ValueError(f"{path}: 빈칸과 선택 경로가 일치하지 않는다")


def _check_pipeline_run(directory: str, name: str, pages: list[PipelinePage]) -> None:
    run = pages[0].run
    if run is None or any(page.run != run for page in pages):
        raise ValueError(f"{directory}: 서로 다른 파이프라인 실행의 페이지가 섞여 있다")
    if run.source_name != name:
        raise ValueError(
            f"{directory}: --document의 PDF 이름 {name!r}이 실행에 기록된 "
            f"원본 PDF 이름 {run.source_name!r}과 일치하지 않는다"
        )
    if len(pages) != run.page_count or {p.page.page_no for p in pages} != set(
        range(1, len(pages) + 1)
    ):
        raise ValueError(f"{directory}: 실행에 기록된 페이지 수 또는 쪽 번호가 맞지 않는다")
