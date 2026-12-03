"""규칙 기반 선택기. 신호별 점수를 가중합해 빈칸으로 만들 토큰을 고른다.

같은 줄에서 이어진 강조 토큰(굵게, 또는 큰 글자)은 구 하나로 묶어 칸 하나로 가린다.
"""

import math
import random
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from cloze.core.filter import excluded_count, word_key
from cloze.core.models import PageCandidates, PageTokens, Policy, Selection, Slot, Token
from cloze.core.phrase import adjacent, is_phrase, splits

# [가설] 신호별 가중치. 합은 1이다. 실데이터로 보정한다(selection-and-quality-gate.md 2.5절).
WEIGHT_SIZE = 0.35
WEIGHT_BOLD = 0.25
WEIGHT_HEADING = 0.20
WEIGHT_FREQUENCY = 0.20
# [가설] 페이지 중앙값의 이 배수 이상이면 글자 크기 신호가 최대다.
SIZE_RATIO_CAP = 2.0
# [가설] 문서의 줄 중 글자 크기 상위 이 비율을 제목급으로 본다.
HEADING_LINE_RATIO = 0.1
# [가설] 제목급 경계와 줄 크기 중앙값, 토큰과 제목급 경계가 이 값(pt) 안이면 같은 크기로 본다.
# 같은 크기로 쓴 본문 줄이 추출 오차(1e-13pt 수준)로 중앙값보다 커져 제목급이 되는 것을 막는다.
HEADING_SIZE_MARGIN = 0.5
BOLD_MARKERS = ("BOLD", "BLACK", "HEAVY")
MAX_PER_LINE = 2
# [가설] 굵지 않아도 페이지 중앙값의 이 배수 이상인 글자 크기면 강조로 보고 구로 묶을 수 있다.
PHRASE_SIZE_RATIO = 1.2
# [가설] 이웃 토큰의 글자 크기 차이가 이 값(pt) 이하이면 같은 스타일로 본다.
PHRASE_SIZE_TOLERANCE = 0.5
# 부동소수 오차가 동점을 깨지 않도록 점수를 이 자릿수로 반올림해 비교한다.
SCORE_DIGITS = 9


@dataclass(frozen=True)
class DocStats:
    frequency: Counter[str]
    heading_words: frozenset[str]
    # 제목급 줄의 경계 크기. 제목급이 없으면 무한대다.
    heading_size: float = math.inf


def build_doc_stats(pages: list[PageTokens], candidates: list[PageCandidates]) -> DocStats:
    """후보 토큰만 센다. 불용어와 머리글 반복이 점수를 부풀리지 않게 하기 위해서다."""
    kept_ids = {item.page_no: set(item.candidate_ids) for item in candidates}
    lines: dict[tuple[int, int], list[Token]] = defaultdict(list)
    for page in pages:
        for token in page.tokens:
            if token.id in kept_ids.get(page.page.page_no, set()):
                lines[(page.page.page_no, token.line_id)].append(token)
    words = (word_key(token.text) for tokens in lines.values() for token in tokens)
    heading_words, heading_size = _headings(lines.values())
    return DocStats(
        frequency=Counter(words), heading_words=heading_words, heading_size=heading_size
    )


def _headings(lines: Iterable[list[Token]]) -> tuple[frozenset[str], float]:
    """제목급 줄의 단어와 제목급 경계 크기."""
    groups = list(lines)
    if not groups:
        return frozenset(), math.inf
    sizes = [max(token.font_size for token in tokens) for tokens in groups]
    threshold = _heading_threshold(sizes)
    words = frozenset(
        word_key(token.text)
        for tokens, size in zip(groups, sizes, strict=True)
        if size >= threshold
        for token in tokens
    )
    return words, threshold


def _heading_threshold(sizes: list[float]) -> float:
    """상위 비율의 경계 크기. 중앙값보다 HEADING_SIZE_MARGIN 넘게 크지 않으면
    제목급이 없다고 보고 무한대를 돌려준다."""
    top_count = math.ceil(len(sizes) * HEADING_LINE_RATIO)
    threshold = sorted(sizes, reverse=True)[top_count - 1]
    return threshold if threshold > statistics.median(sizes) + HEADING_SIZE_MARGIN else math.inf


def size_signal(token: Token, page_median: float) -> float:
    ratio = token.font_size / page_median
    return min(max((ratio - 1.0) / (SIZE_RATIO_CAP - 1.0), 0.0), 1.0)


def bold_signal(token: Token) -> float:
    name = token.fontname.upper()
    return 1.0 if any(marker in name for marker in BOLD_MARKERS) else 0.0


def heading_signal(token: Token, stats: DocStats) -> float:
    """제목급 줄의 단어가 제목보다 작은 글자(본문)로 다시 나오면 1이다.
    제목 크기의 토큰 자신은 0이다. 크기 신호를 이미 받으므로 같은 크기를 두 번 세지 않고,
    제목에만 있고 본문에서 설명하지 않는 단어는 떠올릴 근거가 같은 쪽에 없기 때문이다."""
    if heading_sized(token, stats):
        return 0.0
    return 1.0 if word_key(token.text) in stats.heading_words else 0.0


def heading_sized(token: Token, stats: DocStats) -> bool:
    """제목급 크기로 쓴 토큰인가. 추출 오차를 HEADING_SIZE_MARGIN만큼 허용한다."""
    return token.font_size >= stats.heading_size - HEADING_SIZE_MARGIN


def frequency_signal(token: Token, stats: DocStats) -> float:
    """한 번만 나오면 0, 문서에서 가장 많이 나온 단어면 1이다."""
    count = stats.frequency[word_key(token.text)]
    highest = max(stats.frequency.values(), default=0)
    if count <= 1 or highest <= 1:
        return 0.0
    return math.log(count) / math.log(highest)


def score_token(token: Token, page_median: float, stats: DocStats) -> float:
    return (
        WEIGHT_SIZE * size_signal(token, page_median)
        + WEIGHT_BOLD * bold_signal(token)
        + WEIGHT_HEADING * heading_signal(token, stats)
        + WEIGHT_FREQUENCY * frequency_signal(token, stats)
    )


def select_rule(
    page: PageTokens,
    candidates: PageCandidates,
    policy: Policy,
    avoid: set[int],
    doc_stats: DocStats,
) -> Selection:
    """칸 하나는 토큰 하나 또는 구 하나다. 구도 목표 개수와 MAX_PER_LINE에서 한 칸으로 센다.
    프리셋은 아직 concept뿐이라 preset 값으로 갈라지지 않는다."""
    target = target_count(page, candidates, policy)
    ranked = _rank(page, candidates, policy.seed, doc_stats)
    # avoid에 든 토큰을 뒤로 보내, 후보가 모자랄 때만 다시 쓰이게 한다.
    # 구는 토큰 하나라도 avoid에 들면 통째로 뒤로 간다.
    fresh = [unit for unit in ranked if not any(token.id in avoid for token in unit)]
    reused = [unit for unit in ranked if any(token.id in avoid for token in unit)]
    # 제목에만 있는 단어도 같은 방식으로 뒤로 보낸다. avoid보다는 앞에 두어 다시 만들기의
    # "이전 칸을 피한다"를 먼저 지킨다.
    body = _body_words(page, candidates, doc_stats)
    ordered = [
        *(unit for unit in fresh if not _title_only(unit, body, doc_stats)),
        *(unit for unit in fresh if _title_only(unit, body, doc_stats)),
        *reused,
    ]
    spans = sorted([token.id for token in unit] for unit in _pick(ordered, target))
    return Selection(spans=spans, slots=[Slot() for _ in spans], source="rule")


type Unit = list[Token]

# 본문 단어에 넣지 않는 제외 이유.
_NOT_BODY = frozenset({"noncontent", "header_footer", "footer_phrase"})


def _body_words(page: PageTokens, candidates: PageCandidates, stats: DocStats) -> set[str]:
    """같은 쪽에서 제목급보다 작은 글자로 쓴 단어. 후보가 아닌 토큰도 넣는다.
    학생이 칸을 보며 함께 읽는 글이기 때문이다. 표지 등 비학습 영역과 머리글·바닥글은 뺀다.
    바닥글에 반복되는 과목명은 칸을 떠올릴 근거가 되는 설명이 아니기 때문이다."""
    outside = {item.id for item in candidates.excluded if item.reason in _NOT_BODY}
    return {
        word_key(token.text)
        for token in page.tokens
        if token.id not in outside and not heading_sized(token, stats)
    }


def _title_only(unit: Unit, body: set[str], stats: DocStats) -> bool:
    """제목급 크기 토큰으로만 된 칸인데, 그 단어가 같은 쪽 본문에 다시 나오지 않는가.
    라벨 기준(label-guide.md 3절 애매)대로 학생이 떠올릴 근거가 같은 쪽에 없다."""
    return all(heading_sized(token, stats) for token in unit) and not all(
        word_key(token.text) in body for token in unit
    )


def target_count(page: PageTokens, candidates: PageCandidates, policy: Policy) -> int:
    """목표 빈칸 수. 문제 영역과 비학습 영역을 뺀 단어 수에 비례한다."""
    excluded = excluded_count(candidates, "question_region") + excluded_count(
        candidates, "noncontent"
    )
    countable = len(page.tokens) - excluded
    return round(countable * policy.density / 100)


def _rank(page: PageTokens, candidates: PageCandidates, seed: int, stats: DocStats) -> list[Unit]:
    """칸 후보(토큰 하나 또는 구)를 점수 순으로 돌려준다. 구의 점수는 토큰 점수의 평균이다."""
    allowed = set(candidates.candidate_ids)
    tokens = sorted((token for token in page.tokens if token.id in allowed), key=lambda t: t.id)
    if not tokens:
        return []
    noncontent = {item.id for item in candidates.excluded if item.reason == "noncontent"}
    median = statistics.median(
        token.font_size for token in page.tokens if token.id not in noncontent
    )
    units = _units(tokens, median)
    # 보안 용도가 아니라, 같은 입력에 같은 결과를 내면서 동점 순서만 정하는 난수다.
    # 구가 없는 페이지는 units가 토큰 순서 그대로라 구를 넣기 전과 같은 순서로 섞인다.
    random.Random(seed).shuffle(units)  # nosec B311
    return sorted(units, key=lambda unit: -round(_unit_score(unit, median, stats), SCORE_DIGITS))


def _unit_score(unit: Unit, median: float, stats: DocStats) -> float:
    return statistics.fmean(score_token(token, median, stats) for token in unit)


def _units(tokens: list[Token], median: float) -> list[Unit]:
    """이어진 강조 구간을 구로 묶는다. 구가 될 수 없는 구간(MAX_PHRASE_TOKENS보다 길거나 끝 어절에
    조사·어미가 붙음, phrase.is_phrase)은 토큰 하나씩 둔다."""
    units: list[Unit] = []
    for run in _runs(tokens, median):
        if is_phrase(run):
            units.append(run)
        else:
            units.extend([token] for token in run)
    return units


def _runs(tokens: list[Token], median: float) -> list[Unit]:
    """id 순서의 후보 토큰을 묶일 수 있는 구간으로 나눈다.
    후보가 아닌 토큰은 빠져 있으므로 id가 끊겨 경계가 된다."""
    runs: list[Unit] = []
    for token in tokens:
        if runs and _joins(runs[-1][-1], token, median):
            runs[-1].append(token)
        else:
            runs.append([token])
    return runs


def _joins(left: Token, right: Token, median: float) -> bool:
    """같은 줄의 바로 다음 토큰이고, 둘 다 같은 강조 스타일이며, 사이에 구를 끊는 표시가 없는가."""
    return adjacent(left, right) and _same_emphasis(left, right, median) and not splits(left, right)


def _same_emphasis(left: Token, right: Token, median: float) -> bool:
    same_style = (
        bold_signal(left) == bold_signal(right)
        and abs(left.font_size - right.font_size) <= PHRASE_SIZE_TOLERANCE
    )
    emphasized = bold_signal(left) == 1.0 or left.font_size >= median * PHRASE_SIZE_RATIO
    return same_style and emphasized


def _pick(ranked: list[Unit], target: int) -> list[Unit]:
    """단어 하나라도 이미 고른 칸과 겹치는 칸은 건너뛴다.
    구 안의 단어도 다른 칸에 또 가리지 않는다."""
    chosen: list[Unit] = []
    per_line: Counter[int] = Counter()
    seen: set[str] = set()
    for unit in ranked:
        keys = {word_key(token.text) for token in unit}
        line = unit[0].line_id
        if len(chosen) < target and per_line[line] < MAX_PER_LINE and not keys & seen:
            chosen.append(unit)
            per_line[line] += 1
            seen |= keys
    return chosen
