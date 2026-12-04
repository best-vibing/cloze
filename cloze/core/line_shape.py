"""Measure the position, size, and text of one extracted text line."""

import math
import re
import unicodedata

from cloze.core.models import Token

type Line = list[Token]

_PROSE_OR_CODE = re.compile(r"[;=:{}/!?]|[.!?]$")


def reliable(token: Token) -> bool:
    left, top_, right, bottom_ = token.bbox
    return (
        0 <= left < right <= 1
        and 0 <= top_ < bottom_ <= 1
        and 0 < token.font_size < math.inf
        and bool(token.text.strip())
        and "�" not in token.text
    )


def short_label(line: Line) -> bool:
    label = text(line)
    return (
        0 < len(label.split()) <= 9
        and len(label) <= 85
        and not _PROSE_OR_CODE.search(label)
        and not code_font(line)
    )


def text(line: Line) -> str:
    joined = " ".join(token.text for token in sorted(line, key=lambda token: token.bbox[0]))
    return " ".join(unicodedata.normalize("NFKC", joined).casefold().split())


def marker(line: Line) -> str:
    return re.sub(r"\s*&\s*", "&", text(line)).rstrip(".!:")


def code_font(line: Line) -> bool:
    return any(
        name in token.fontname.casefold()
        for token in line
        for name in ("courier", "mono", "consolas")
    )


def centered(line: Line) -> bool:
    left = min(token.bbox[0] for token in line)
    right = max(token.bbox[2] for token in line)
    return abs((left + right) / 2 - 0.5) <= 0.13


def top(line: Line) -> float:
    return min(token.bbox[1] for token in line)


def bottom(line: Line) -> float:
    return max(token.bbox[3] for token in line)


def size(line: Line) -> float:
    return min(token.font_size for token in line)
