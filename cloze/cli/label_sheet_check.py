"""라벨 시트 CSV의 열·값을 검증한다. 라벨 기준은 docs/design/label-guide.md."""

import csv
import math
import re
from io import StringIO

from cloze.core.quality_calibration import LABELS

COLUMNS = (
    "file",
    "page",
    "order",
    "answer",
    "context_before",
    "context_after",
    "extract_version",
    "answer_len",
    "hangul",
    "exposure_count",
    "page_target",
    "page_survival",
    "score",
    "size_signal",
    "bold_signal",
    "heading_signal",
    "frequency_signal",
    "label",
    "labeler",
)
INTEGER_COLUMNS = (
    "page",
    "order",
    "extract_version",
    "answer_len",
    "hangul",
    "exposure_count",
    "page_target",
)
UNIT_COLUMNS = (
    "page_survival",
    "score",
    "size_signal",
    "bold_signal",
    "heading_signal",
    "frequency_signal",
)


def _integer(column: str, value: str) -> str:
    """정수 열을 검증하고 같은 숫자를 나타내는 식별자를 정규화한다."""
    if re.fullmatch(r"[0-9]+", value) is None:
        raise ValueError(f"{column}: expected a nonnegative integer")
    number = int(value)
    minimum = int(column in INTEGER_COLUMNS[:3])
    maximum = 1 if column == "hangul" else number
    if not minimum <= number <= maximum:
        raise ValueError(f"{column}: integer outside permitted range")
    return str(number)


def _numbers(record: dict[str, str]) -> None:
    """기존 정수 열과 비율·신호 열의 자료형과 범위를 검증한다."""
    for column in INTEGER_COLUMNS:
        record[column] = _integer(column, record[column])
    for column in UNIT_COLUMNS:
        try:
            value = float(record[column])
        except ValueError:
            raise ValueError(f"{column}: expected a number") from None
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"{column}: expected a finite value in [0, 1]")


def read_sheet(
    text: str,
    *,
    completed: bool,
) -> tuple[list[dict[str, str]], list[str]]:
    """기존 시트를 검증한다. 중간 검사에서는 아직 라벨이 없는 행도 허용한다."""
    reader = csv.DictReader(StringIO(text.removeprefix("﻿"), newline=""), strict=True)
    try:
        header = reader.fieldnames or []
        records = list(reader)
    except csv.Error as error:
        raise ValueError(f"{reader.line_num}줄: 잘못된 CSV 인용 구문") from error
    if not all(map(str.strip, header)) or len(set(header)) != len(header):
        return records, ["비어 있거나 중복된 열 이름 (blank or duplicate header)"]
    if not completed and set(header) == {"label", "labeler"}:
        return records, check_rows(records)
    if not set(COLUMNS) <= set(header):
        return records, ["필수 열 누락 (missing label-sheet columns)"]
    return records, check_rows(records) + _check_full_records(records, completed)


def _check_full_records(records: list[dict[str, str]], completed: bool) -> list[str]:
    problems: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()
    versions: set[str] = set()
    for line, record in enumerate(records, start=2):
        if not all(isinstance(value, str) for value in record.values()):
            continue  # check_rows reports column count mismatches.
        try:
            _check_full_record(record, completed, seen)
            versions.add(record["extract_version"])
        except ValueError as error:
            problems.append(f"{line}줄: {error}")
    if len(versions) > 1:
        problems.append("한 시트에 서로 다른 extract_version이 있다. 버전별로 나누어 검사한다.")
    return problems


def _check_full_record(
    record: dict[str, str],
    completed: bool,
    seen: set[tuple[str, str, str, str]],
) -> None:
    _numbers(record)
    _check_required_text(record)
    if completed and not record["label"]:
        raise ValueError("Missing label")
    record["labeler"] = record["labeler"].strip()
    if not record["label"]:
        return
    key = (record["labeler"], record["file"].strip(), record["page"], record["order"])
    if key in seen:
        raise ValueError("Duplicate blank for the same evaluator")
    seen.add(key)


def _check_required_text(record: dict[str, str]) -> None:
    for column in ("file", "answer"):
        if not record[column].strip():
            raise ValueError(f"Missing {column}")


def check_rows(records: list[dict[str, str]]) -> list[str]:
    """줄 번호는 머리글을 1줄로 센다. 아직 안 채운 칸(label 빈 칸)은 문제로 보지 않는다."""
    if records and not {"label", "labeler"} <= records[0].keys():
        return ["label·labeler 열이 없다"]
    problems: list[str] = []
    for line, record in enumerate(records, start=2):
        # DictReader는 모자란 칸을 None, 남는 칸을 키 None의 리스트로 채운다.
        if not all(isinstance(value, str) for value in record.values()):
            problems.append(f"{line}줄: 열 수가 머리글과 다르다")
            continue
        problems.extend(f"{line}줄: {problem}" for problem in _label_problems(record))
    return problems


def _label_problems(record: dict[str, str]) -> list[str]:
    # 보정 계산(parse_label_csv)은 label을 strip하지 않고 그대로 비교한다.
    problems: list[str] = []
    label = record["label"]
    if label != label.strip():
        problems.append(f"label '{label}' 앞뒤에 공백이 있다")
    elif label and label not in LABELS:
        problems.append(f"label '{label}'은 {' / '.join(LABELS)} 중 하나가 아니다")
    if label and not record["labeler"].strip():
        problems.append("labeler가 비어 있다")
    return problems
