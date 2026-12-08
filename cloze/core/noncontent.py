"""Find high-confidence non-learning regions using the extracted text layer."""

from cloze.core.cover_rules import is_closing, is_cover
from cloze.core.line_shape import Line, bottom, top
from cloze.core.models import PageTokens
from cloze.core.question_region import slide_boundaries


def noncontent_ids(
    page: PageTokens,
    lines: list[Line],
    repeated: set[int],
    cover_metadata: set[int],
    *,
    first: bool,
    last: bool,
) -> set[int]:
    if not (first or last) or page.page.source != "textlayer" or page.page.height_pt <= 0:
        return set()
    height = page.page.height_pt
    ordered = sorted(
        (line for line in lines if not all(token.id in repeated for token in line)), key=top
    )
    if first and is_cover(ordered, height, cover_metadata, mixed=False):
        return _ids(ordered)
    upper, lower = _split(page, ordered, repeated)
    excluded = []
    if first and len(lower) >= 2 and is_cover(upper, height, cover_metadata, mixed=True):
        excluded.extend(upper)
    if last and is_closing(lower or upper, height, mixed=bool(lower)):
        excluded.extend(lower or upper)
    return _ids(excluded)


def _ids(lines: list[Line]) -> set[int]:
    return {token.id for line in lines for token in line}


def _split(
    page: PageTokens, lines: list[Line], repeated: set[int]
) -> tuple[list[Line], list[Line]]:
    boundary = next((y for y in slide_boundaries(page, repeated) if 0.35 <= y <= 0.65), None)
    if boundary is None:
        if not all(bottom(line) <= 0.46 or top(line) >= 0.54 for line in lines):
            return lines, []
        boundary = 0.5
    upper = [line for line in lines if bottom(line) <= boundary]
    lower = [line for line in lines if top(line) > boundary]
    if upper and lower and len(upper) + len(lower) == len(lines):
        return upper, lower
    return lines, []
