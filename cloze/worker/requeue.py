"""멈춘 세트를 다시 등록하는 명령(#52). 정리 작업(#30)이 v1에서 빠져, 멈췄는지는 사람이 보고
이 명령이 다시 등록한다(신뢰성 설계 1.1의 4번).

    uv run python -m cloze.worker.requeue <세트 ID> ...      # 고른 세트
    uv run python -m cloze.worker.requeue --older-than 10    # 10분 넘게 멈춘 queued·running 전부

끝 상태(done·partial·failed)인 세트는 건너뛴다. 횟수 상한은 다시 받은 워커가 run_count로
판단한다(run.py). Redis에 쪽지가 아직 남아 있었다면 한 번 더 도는데, 워커는 끝 상태면 바로
끝나고 겹친 실행은 쪽 저장을 차례로 한다.
"""

import argparse
import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta

from sqlalchemy import ColumnElement, func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.infra.db.blank_sets import BlankSetRow

type Sessions = async_sessionmaker[AsyncSession]
type Enqueue = Callable[[uuid.UUID], Awaitable[None]]


async def requeue(
    sessions: Sessions,
    enqueue: Enqueue,
    *,
    set_ids: Sequence[uuid.UUID] = (),
    older_than: timedelta | None = None,
) -> list[uuid.UUID]:
    """다시 등록한 세트 ID를 돌려준다."""
    if not set_ids and older_than is None:
        raise ValueError("세트 ID나 --older-than 중 하나는 있어야 한다")
    where: list[ColumnElement[bool]] = [BlankSetRow.status.in_(("queued", "running"))]
    if set_ids:
        where.append(BlankSetRow.id.in_(set_ids))
    if older_than is not None:
        where.append(BlankSetRow.updated_at < func.clock_timestamp() - older_than)
    async with sessions() as session:
        # 고르면서 updated_at을 지금으로 바꾼다(선점). --older-than으로 두 번 동시에 돌려도
        # 늦은 쪽의 UPDATE는 먼저 쪽 커밋 뒤 조건을 다시 보고 빠지므로 한 번만 등록한다.
        claimed = list(
            await session.scalars(
                update(BlankSetRow)
                .where(*where)
                .values(updated_at=func.clock_timestamp())
                .returning(BlankSetRow.id)
            )
        )
        await session.commit()
    for set_id in claimed:
        await enqueue(set_id)
    return claimed


async def _main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m cloze.worker.requeue", description=__doc__)
    parser.add_argument("set_ids", nargs="*", type=uuid.UUID, help="다시 등록할 세트 ID")
    parser.add_argument("--older-than", type=float, metavar="분", help="이만큼 넘게 멈춘 세트 전부")
    args = parser.parse_args(argv)
    if not args.set_ids and args.older_than is None:
        parser.error("세트 ID나 --older-than 중 하나를 준다")

    from cloze.config import load_settings
    from cloze.infra.db import make_engine, make_sessionmaker
    from cloze.worker import broker, process_set

    async def enqueue(set_id: uuid.UUID) -> None:
        await process_set.kiq(str(set_id))

    engine = make_engine(load_settings())
    try:
        older = None if args.older_than is None else timedelta(minutes=args.older_than)
        done = await requeue(
            make_sessionmaker(engine), enqueue, set_ids=args.set_ids, older_than=older
        )
    finally:
        await engine.dispose()
        await broker.shutdown()
    print(f"다시 등록 {len(done)}건: " + (", ".join(map(str, done)) or "없음"))


if __name__ == "__main__":
    asyncio.run(_main(), loop_factory=asyncio.SelectorEventLoop)
