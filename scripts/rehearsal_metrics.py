"""리허설 측정(#61): 10쪽 처리 시간, 품질 게이트 통과율, Gemini 호출 수를 DB에서 읽기만 한다.

기간 안에 만든 세트(blank_sets.created_at)만 센다. 결과는 #61에 붙일 마크다운 표다.

로컬:      uv run python -m scripts.rehearsal_metrics --since 2026-12-08T14:00+09:00
시연 기기: 운영 이미지에는 scripts/가 없고 postgres 포트도 열려 있지 않아, 워커 컨테이너의
          python에 표준 입력으로 넘긴다.
  docker compose -f deploy/compose.yml exec -T worker python - --since 2026-12-08T14:00+09:00 \
    < scripts/rehearsal_metrics.py

- 처리 시간은 created_at → finished_at이다. 큐에서 기다린 시간이 들어간다(DB에 시작 시각이 없다).
- 게이트 통과율은 Gemini가 선택을 답한 쪽(그 쪽의 select 호출 가운데 outcome이 ok·invalid인
  것이 있는 쪽) 가운데 결과가 게이트를 통과해 selection_source가 gemini인 쪽의 비율이다.
  quality.attempts는 호출 전에 올라가 영구 오류·하루 한도로 답을 못 받은 쪽도 1이 되므로
  쓰지 않는다. 글자가 없는 쪽, Gemini가 답하지 못한 쪽(quota·permanent뿐), 그만 부른 뒤의
  쪽은 빠진다.
"""

import argparse
import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from cloze.config import load_settings
from cloze.infra.db import make_engine

_PERIOD = (
    "s.created_at >= :since AND (CAST(:until AS timestamptz) IS NULL OR s.created_at < :until)"
)

TIME_SQL = f"""
SELECT count(*) AS sets,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY secs) AS p50,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY secs) AS p95,
       max(secs) AS max
FROM (SELECT extract(epoch FROM s.finished_at - s.created_at) AS secs
      FROM blank_sets s
      WHERE {_PERIOD} AND s.progress_total = :pages
        AND s.status IN ('done', 'partial') AND s.finished_at IS NOT NULL) t
"""

GATE_SQL = f"""
SELECT count(*) AS pages,
       count(*) FILTER (WHERE answered) AS tried,
       count(*) FILTER (WHERE answered AND source = 'gemini') AS passed,
       count(*) FILTER (WHERE answered AND source = 'gemini' AND attempts = 1) AS passed_first,
       count(*) FILTER (WHERE source = 'rule') AS n_rule,
       count(*) FILTER (WHERE source = 'none') AS n_none
FROM (SELECT p.selection_source AS source,
             (p.quality ->> 'attempts')::int AS attempts,
             EXISTS (SELECT 1 FROM llm_calls c
                     WHERE c.set_id = p.set_id AND c.page_no = p.page_no
                       AND c.kind = 'select' AND c.outcome IN ('ok', 'invalid')) AS answered
      FROM blank_set_pages p JOIN blank_sets s ON s.id = p.set_id
      WHERE {_PERIOD}) t
"""

CALLS_SQL = f"""
SELECT count(DISTINCT s.id) AS sets,
       count(c.id) AS calls,
       count(c.id) FILTER (WHERE c.kind = 'analyze') AS n_analyze,
       count(c.id) FILTER (WHERE c.kind = 'select') AS n_select,
       count(c.id) FILTER (WHERE c.outcome = 'ok') AS ok,
       count(c.id) FILTER (WHERE c.outcome <> 'ok') AS not_ok,
       count(c.id) FILTER (WHERE c.outcome = 'quota') AS quota,
       count(DISTINCT s.id) FILTER (WHERE s.fallback_reason = 'llm_quota') AS quota_sets
FROM blank_sets s LEFT JOIN llm_calls c ON c.set_id = s.id
WHERE {_PERIOD}
"""


async def collect(
    conn: AsyncConnection, since: datetime, until: datetime | None, pages: int = 10
) -> dict[str, dict[str, Any]]:
    """세 표의 원자료. 읽기 전용 트랜잭션에서 SELECT만 한다."""
    await conn.execute(text("SET TRANSACTION READ ONLY"))
    params: dict[str, Any] = {"since": since, "until": until, "pages": pages}
    return {
        name: dict((await conn.execute(text(sql), params)).mappings().one())
        for name, sql in (("time", TIME_SQL), ("gate", GATE_SQL), ("calls", CALLS_SQL))
    }


def _secs(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}초"


def _ratio(part: int, whole: int) -> str:
    return "-" if whole == 0 else f"{part / whole:.1%} ({part}/{whole})"


def render(data: Mapping[str, Mapping[str, Any]], pages: int = 10) -> str:
    time, gate, calls = data["time"], data["gate"], data["calls"]
    per_set = "-" if calls["sets"] == 0 else f"{calls['calls'] / calls['sets']:.1f}"
    rows = [
        (
            f"{pages}쪽 처리 시간 P50 / P95 / 최대",
            f"{_secs(time['p50'])} / {_secs(time['p95'])} / {_secs(time['max'])}",
            f"세트 {time['sets']}개, 등록→완료(큐 대기 포함)",
        ),
        (
            "품질 게이트 통과율(Gemini)",
            _ratio(gate["passed"], gate["tried"]),
            f"첫 시도 통과 {gate['passed_first']}쪽",
        ),
        (
            "쪽 출처 gemini / rule / none",
            f"{gate['passed']} / {gate['n_rule']} / {gate['n_none']}",
            f"전체 {gate['pages']}쪽",
        ),
        ("Gemini 호출 수", f"{calls['calls']}회", f"세트 {calls['sets']}개, 세트당 {per_set}회"),
        ("호출 종류 analyze / select", f"{calls['n_analyze']} / {calls['n_select']}", ""),
        (
            "호출 결과 ok / 그 밖",
            f"{calls['ok']} / {calls['not_ok']}",
            f"quota {calls['quota']}회, llm_quota 세트 {calls['quota_sets']}개",
        ),
    ]
    lines = ["| 항목 | 값 | 비고 |", "|---|---|---|"]
    lines += [f"| {name} | {value} | {note} |" for name, value, note in rows]
    return "\n".join(lines)


async def _main(since: datetime, until: datetime | None, pages: int) -> None:
    engine = make_engine(load_settings())
    try:
        async with engine.connect() as conn:
            data = await collect(conn, since, until, pages)
            await conn.rollback()
    finally:
        await engine.dispose()
    print(render(data, pages))


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", type=datetime.fromisoformat, required=True, help="시간대 포함")
    parser.add_argument("--until", type=datetime.fromisoformat)
    parser.add_argument("--pages", type=int, default=10, help="처리 시간을 잴 세트의 쪽 수")
    args = parser.parse_args(argv)
    if any(value is not None and value.tzinfo is None for value in (args.since, args.until)):
        parser.error(
            "--since·--until에 시간대를 붙인다(예: +09:00). 없으면 DB 시간대(UTC)로 읽힌다"
        )
    # Windows 기본 루프(Proactor)는 psycopg 비동기 모드를 지원하지 않는다.
    asyncio.run(_main(args.since, args.until, args.pages), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
