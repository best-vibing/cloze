"""품질 게이트 기준값 보정(#40) 1차용 라벨 시트. 라벨 기준은 docs/design/label-guide.md.

uv run python -m cloze.cli.label_sheet make [--out FILE] [--force]
uv run python -m cloze.cli.label_sheet from-pipeline --document PDF DIR --density N --out FILE
uv run python -m cloze.cli.label_sheet check FILE

make: CLOZE_SAMPLES_DIR 폴더의 PDF마다 규칙 기반 선택 결과를 뽑아 빈칸 한 칸이 한 줄인 CSV로 쓴다.
seed·density를 고정해 다시 뽑아도 같은 결과가 나온다. label·labeler 칸은 사람이 채운다.
check: 라벨을 채운 CSV에서 label 값이 좋음 / 애매 / 나쁨 중 하나인지, labeler가 있는지 본다.
"""

import argparse
import csv
import statistics
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from pdfplumber.utils.exceptions import PdfminerException

from cloze.cli.__main__ import _answers
from cloze.cli.label_sheet_check import (
    COLUMNS,
    INTEGER_COLUMNS,
    UNIT_COLUMNS,
    check_rows,
    read_sheet,
)
from cloze.cli.label_sheet_pipeline import load_pipeline_document
from cloze.config import load_settings
from cloze.core.extract import EXTRACT_VERSION, extract_tokens
from cloze.core.filter import filter_candidates, word_key
from cloze.core.gate import answer_occurrences, answer_unit_key
from cloze.core.models import DEFAULT_DENSITY, PageTokens, Policy, Selection, Token
from cloze.core.pipeline import SelectionSource
from cloze.core.quality_calibration import LABELS
from cloze.core.select.rule import (
    DocStats,
    bold_signal,
    build_doc_stats,
    frequency_signal,
    heading_signal,
    score_token,
    select_rule,
    size_signal,
    target_count,
)

__all__ = [
    "COLUMNS",
    "DENSITY",
    "INTEGER_COLUMNS",
    "SEED",
    "UNIT_COLUMNS",
    "check_rows",
    "main",
    "pdf_rows",
    "read_sheet",
]

# 라벨러끼리, 그리고 다시 뽑을 때 결과가 같도록 고정한다. CLI 기본값과 같다.
SEED = 0
DENSITY = DEFAULT_DENSITY
# 정답 앞뒤로 보여 줄 토큰 수. 다른 빈칸은 [글자]로 표시한다.
CONTEXT_TOKENS = 6
DEFAULT_OUT = Path("out/labels/rule.csv")

MISSING_SAMPLES = (
    "CLOZE_SAMPLES_DIR이 비어 있다. 수업 PDF를 둔 폴더를 .env나 환경 변수로 지정한다.\n"
    "예: CLOZE_SAMPLES_DIR=C:/samples (PDF는 레포에 넣지 않는다)"
)

type Row = dict[str, str | int | float]
type BlankSpec = tuple[int, list[int], str]


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    if args.command == "make":
        _make(args.out, args.force)
    elif args.command == "from-pipeline":
        try:
            _from_pipeline(args.document, args.out, args.density, args.force)
        except (OSError, ValueError) as error:
            raise SystemExit(str(error)) from None
    else:
        _check(args.file)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cloze.cli.label_sheet")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("make", help="CLOZE_SAMPLES_DIR의 PDF로 라벨 시트를 만든다")
    make.add_argument("--out", type=Path, default=DEFAULT_OUT)
    make.add_argument("--force", action="store_true", help="이미 있는 파일을 덮어쓴다")
    pipeline = commands.add_parser("from-pipeline", help="저장한 페이지 결과로 라벨 시트를 만든다")
    pipeline.add_argument(
        "--document", nargs=2, action="append", required=True, metavar=("PDF", "DIR")
    )
    pipeline.add_argument("--out", type=Path, required=True)
    pipeline.add_argument("--density", type=float, help="기록된 실행 밀도와 일치하는지 확인한다")
    pipeline.add_argument("--force", action="store_true")
    check = commands.add_parser("check", help="라벨을 채운 시트의 label·labeler 값을 검사한다")
    check.add_argument("file", type=Path)
    return parser


def _make(out: Path, force: bool) -> None:
    pdfs = _sample_pdfs(load_settings().samples_dir)
    _check_output_path(out, force)
    rows: list[Row] = []
    for pdf in pdfs:
        try:
            pdf_result = pdf_rows(pdf)
        except (OSError, PdfminerException) as error:
            raise SystemExit(f"{pdf.name}: PDF를 읽을 수 없다: {error}") from None
        rows.extend(pdf_result)
    _write_sheet(out, rows, force=force)
    print(f"{len(pdfs)}개 PDF, {len(rows)}칸 → {out} (seed={SEED}, density={DENSITY})")


def _check_output_path(out: Path, force: bool) -> None:
    if out.exists() and not force:
        raise SystemExit(f"{out}이 이미 있다. 채운 라벨을 지키려고 멈춘다(덮어쓰려면 --force).")


def _write_sheet(
    out: Path, rows: list[Row], *, force: bool, columns: tuple[str, ...] = COLUMNS
) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    # 엑셀이 한글을 깨뜨리지 않도록 BOM을 붙인다. 읽을 때는 encoding="utf-8-sig"로 연다.
    with out.open("w" if force else "x", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def _from_pipeline(
    documents: list[list[str]], out: Path, density: float | None, force: bool
) -> None:
    _check_output_path(out, force)
    rows: list[Row] = []
    counts: Counter[SelectionSource] = Counter()
    names = [name.strip() for name, _ in documents]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError("PDF 이름은 비워 두거나 중복할 수 없다")
    for name, (_, directory) in zip(names, documents, strict=True):
        loaded = load_pipeline_document(directory, name, density)
        policy = loaded[0][2]
        stats = build_doc_stats([page for page, _, _ in loaded], [c for _, c, _ in loaded])
        for page, options, _ in loaded:
            source = page.selection.source
            counts[source] += 1
            blanks = [(b.order + 1, b.token_ids, b.answer) for b in page.blanks]
            target = target_count(page, options, policy)
            survival = round(page.selection.quality.survival_ratio, 4)
            rows.extend(
                row | {"selection_source": source}
                for row in _blank_rows(name, page, blanks, target, survival, stats)
            )
    _write_sheet(out, rows, force=force, columns=(*COLUMNS, "selection_source"))
    print(
        f"{len(rows)}칸 → {out} "
        f"(gemini={counts['gemini']}, rule={counts['rule']}, none={counts['none']})"
    )


def _sample_pdfs(samples_dir: Path | None) -> list[Path]:
    if samples_dir is None:
        raise SystemExit(MISSING_SAMPLES)
    if not samples_dir.is_dir():
        raise SystemExit(f"CLOZE_SAMPLES_DIR 폴더가 없다: {samples_dir}")
    pdfs = sorted(
        path for path in samples_dir.iterdir() if path.suffix.lower() == ".pdf" and path.is_file()
    )
    if not pdfs:
        raise SystemExit(f"CLOZE_SAMPLES_DIR 폴더에 PDF가 없다: {samples_dir}")
    return pdfs


def pdf_rows(pdf: Path) -> list[Row]:
    """PDF 하나의 빈칸마다 한 줄. order는 cli mask가 쓰는 칸 순서(1부터)와 같다."""
    policy = Policy(preset="concept", density=DENSITY, seed=SEED)
    pages = extract_tokens(pdf.read_bytes())
    if not any(page.tokens for page in pages):
        print(f"{pdf.name}: 추출된 텍스트가 없다", file=sys.stderr)
        return []
    candidates = filter_candidates(pages, policy)
    stats = build_doc_stats(pages, candidates)
    rows: list[Row] = []
    for page, page_candidates in zip(pages, candidates, strict=True):
        selection = select_rule(page, page_candidates, policy, set(), stats)
        target = target_count(page, page_candidates, policy)
        rows += _page_rows(pdf.name, page, selection, target, stats)
    if not rows:
        print(f"{pdf.name}: 규칙 선택기가 고른 빈칸이 없다", file=sys.stderr)
    return rows


def _page_rows(
    name: str, page: PageTokens, selection: Selection, target: int, stats: DocStats
) -> list[Row]:
    survival = round(len(selection.spans) / target, 4) if target else 0.0
    blanks = [
        (order, span, answer)
        for order, (span, answer) in enumerate(
            zip(selection.spans, _answers(page, selection), strict=True), start=1
        )
    ]
    return _blank_rows(name, page, blanks, target, survival, stats)


def _blank_rows(
    name: str,
    page: PageTokens,
    blanks: list[BlankSpec],
    target: int,
    survival: float,
    stats: DocStats,
) -> list[Row]:
    median = statistics.median(token.font_size for token in page.tokens) if page.tokens else 1.0
    position = {token.id: index for index, token in enumerate(page.tokens)}
    units = {order: [page.tokens[position[i]] for i in span] for order, span, _ in blanks}
    exposure = _exposure_counts(page, blanks, units)
    blank_ids = {token_id for _, span, _ in blanks for token_id in span}
    shared: Row = {
        "file": name,
        "page": page.page.page_no,
        "extract_version": EXTRACT_VERSION,
        "page_target": target,
        "page_survival": survival,
    }
    rows: list[Row] = []
    for order, span, answer in sorted(blanks):
        unit = units[order]
        key = "".join(word_key(token.text) for token in unit)
        before, after = _context(page.tokens, position[span[0]], position[span[-1]], blank_ids)
        rows.append(
            shared
            | {
                "order": order,
                "answer": answer,
                "context_before": before,
                "context_after": after,
                "answer_len": len(key),
                "hangul": int(any("가" <= char <= "힣" for char in key)),
                "exposure_count": exposure[order],
                **_signals(unit[0], median, stats),
                "label": "",
                "labeler": "",
            }
        )
    return rows


def _exposure_counts(
    page: PageTokens, blanks: list[BlankSpec], units: dict[int, list[Token]]
) -> dict[int, int]:
    """빈칸마다 같은 정답이 가려지지 않은 채 쪽에 남은 횟수."""
    occurrences = answer_occurrences(page, {len(span) for _, span, _ in blanks})
    keys = {order: answer_unit_key(unit) for order, unit in units.items()}
    covered = Counter(keys.values())
    return {order: len(occurrences[key]) - covered[key] for order, key in keys.items()}


def _signals(token: Token, median: float, stats: DocStats) -> Row:
    return {
        "score": round(score_token(token, median, stats), 4),
        "size_signal": round(size_signal(token, median), 4),
        "bold_signal": bold_signal(token),
        "heading_signal": heading_signal(token, stats),
        "frequency_signal": round(frequency_signal(token, stats), 4),
    }


def _context(tokens: list[Token], first: int, last: int, blank_ids: set[int]) -> tuple[str, str]:
    def show(token: Token) -> str:
        return f"[{token.text}]" if token.id in blank_ids else token.text

    before = tokens[max(0, first - CONTEXT_TOKENS) : first]
    after = tokens[last + 1 : last + 1 + CONTEXT_TOKENS]
    return " ".join(map(show, before)), " ".join(map(show, after))


def _check(path: Path) -> None:
    try:
        records, problems = read_sheet(path.read_text(encoding="utf-8-sig"), completed=False)
    except (ValueError, OSError) as error:
        records, problems = [], [str(error)]
    for problem in problems:
        print(problem, file=sys.stderr)
    counts = Counter((record.get("label") or "").strip() for record in records)
    summary = ", ".join(f"{label} {counts[label]}" for label in LABELS)
    print(f"{len(records)}칸: {summary}, 빈 칸 {counts['']}")
    if problems:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
