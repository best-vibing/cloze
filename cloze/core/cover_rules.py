"""Decide whether lines on the first or last page are a cover or a closing slide."""

import math
import re

from cloze.core.line_shape import (
    Line,
    bottom,
    centered,
    code_font,
    marker,
    reliable,
    short_label,
    size,
    text,
    top,
)

COVER = {"cover", "title slide", "표지"}
CLOSING = {"end", "the end", "thank you", "thanks", "감사합니다", "수고하셨습니다"}
_PRESENTER = re.compile(r"(?:professor|prof\.?|instructor)[ :]+.+|.+\s+교수(?:님)?")


def is_closing(lines: list[Line], height: float, *, mixed: bool) -> bool:
    if len(lines) != 1:
        return False
    line = lines[0]
    return (
        all(map(reliable, line))
        and marker(line) in CLOSING
        and not code_font(line)
        and centered(line)
        and size(line) >= 0.026 * height * (0.5 if mixed else 1.0)
    )


def is_cover(lines: list[Line], height: float, metadata: set[int], *, mixed: bool) -> bool:
    if not lines or not all(reliable(token) for line in lines for token in line):
        return False
    heading = max(lines, key=size)
    region_height = height * (0.5 if mixed else 1.0)
    if marker(heading) in COVER:
        return _is_marked_cover(lines, heading, region_height)
    if mixed and _is_title_block(lines, heading, region_height, metadata):
        return True
    return _is_heading_with_details(lines, heading, region_height, metadata, mixed=mixed)


def _is_marked_cover(lines: list[Line], heading: Line, region_height: float) -> bool:
    return len(lines) == 1 and centered(heading) and size(heading) >= 0.026 * region_height


def _is_title_block(
    lines: list[Line], heading: Line, region_height: float, metadata: set[int]
) -> bool:
    """A 3~4 line title block whose first and last lines are document metadata."""
    return _title_block_frame(lines, heading, region_height, metadata) and _title_block_lines(
        lines, heading
    )


def _title_block_frame(
    lines: list[Line], heading: Line, region_height: float, metadata: set[int]
) -> bool:
    return (
        3 <= len(lines) <= 4
        and lines[0] is heading
        and size(heading) >= 0.042 * region_height
        and short_label(heading)
        and all(token.id in metadata for line in (heading, lines[-1]) for token in line)
    )


def _title_block_lines(lines: list[Line], heading: Line) -> bool:
    if not (short_label(lines[-1]) and size(lines[-1]) <= 0.90 * size(heading)):
        return False
    if not all(_subtitle_line(line, heading) for line in lines[1:-1]):
        return False
    if len(lines) == 3:
        return all(centered(line) for line in lines)
    return _wrapped_subtitle(lines)


def _subtitle_line(line: Line, heading: Line) -> bool:
    return short_label(line) and 0.78 * size(heading) <= size(line) <= 0.90 * size(heading)


def _is_heading_with_details(
    lines: list[Line], heading: Line, region_height: float, metadata: set[int], *, mixed: bool
) -> bool:
    details = [line for line in lines if line is not heading]
    return (
        size(heading) >= 0.042 * region_height
        and short_label(heading)
        and (not mixed or len(details) <= 2 or all(centered(line) for line in lines))
        and 1 <= len(details) <= 6
        and all(_cover_detail(line, heading) for line in details)
        and _cover_evidence(heading, details, metadata, mixed=mixed)
    )


def _wrapped_subtitle(lines: list[Line]) -> bool:
    """Require two visually adjacent lines that read as one short label."""
    upper, lower = lines[1:3]
    left = [min(token.bbox[0] for token in line) for line in lines]
    return (
        (all(centered(line) for line in lines) or max(left) - min(left) <= 0.015)
        and not {"and", "or", "및", "또는", "&"}.isdisjoint(text(upper).split())
        and 0 <= top(lower) - bottom(upper) <= 0.015
        and math.isclose(size(upper), size(lower), rel_tol=0.02)
    )


def _cover_evidence(heading: Line, details: list[Line], metadata: set[int], *, mixed: bool) -> bool:
    if any(_presenter_or_metadata(line, metadata) for line in details):
        return True
    return mixed and _paired_heading(heading, details)


def _presenter_or_metadata(line: Line, metadata: set[int]) -> bool:
    return bool(_PRESENTER.fullmatch(text(line))) or all(token.id in metadata for token in line)


def _paired_heading(heading: Line, details: list[Line]) -> bool:
    return (
        len(heading) >= 2
        and len(details) == 1
        and centered(heading)
        and centered(details[0])
        and top(details[0]) - bottom(heading) <= 0.10
        and top(details[0]) >= bottom(heading)
    )


def _cover_detail(line: Line, heading: Line) -> bool:
    return size(line) <= 0.78 * size(heading) and (
        short_label(line) or bool(_PRESENTER.fullmatch(text(line)))
    )
