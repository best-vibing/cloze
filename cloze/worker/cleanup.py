"""정리 작업(#30). 스케줄러가 매시 정각에 넣고 워커가 실행한다(ADR-011).

1. queued·running인 채로 멈춘 세트를 다시 등록한다(신뢰성 설계 1.1의 4번). 횟수 상한은
   다시 받은 워커가 run_count로 판단해 끝 상태로 보낸다(run.py). 같은 판단을 두 곳에 두지 않는다.
2. 삭제 표시한 문서와, 세트가 하나도 없는 문서(동시 업로드에서 진 쪽, #142)를 행·파일째 지운다.
3. DB 행이 없는 파일(저장 뒤 DB 기록에 실패한 업로드, 지운 세트의 가린 이미지)을 지운다.

두 번 돌아도 결과가 같다: 이미 지운 것은 다음 실행의 조회에 나오지 않는다. 행을 먼저 지우고
커밋한 뒤 파일을 지우므로, 그 사이에 죽으면 남은 파일은 다음 실행의 3번이 지운다.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import ColumnElement, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cloze.infra.db.blank_sets import BlankSetRow
from cloze.infra.db.blanks import BlankRow
from cloze.infra.db.documents import DocumentRow
from cloze.infra.db.pages import BlankSetPageRow, PageRow
from cloze.infra.storage import LocalStorage

logger = logging.getLogger(__name__)

# [가설] 신뢰성 설계 1.1의 4번. running은 쪽마다 updated_at을 갱신하므로 이만큼 멈췄으면
# 쪽지를 잃었다. 워커가 죽은 경우의 재배달(XAUTOCLAIM, 15분)이 먼저 일어나므로, 그 뒤에도
# 멈춰 있을 때만 다시 넣는다.
STUCK_AFTER = timedelta(minutes=30)
# [가설] queued는 워커가 집기 전까지 updated_at이 만든 시각 그대로라, 큐에서 차례를 기다리는
# 세트와 쪽지를 잃은 세트를 시각만으로 가를 수 없다. 작업 하나가 최대 8분이라 앞에 4개만
# 밀려도 30분을 넘기므로 따로 길게 둔다. ponytail: 시각 기준이라 더 오래 밀리면 쪽지가 하나
# 더 들어간다. 스트림 대기 목록을 직접 보려면 Redis를 조회해야 해서 시연 규모에서는 하지 않는다.
QUEUED_STUCK_AFTER = timedelta(hours=2)
# [가설] #30: 막 저장한 파일(DB 기록 직전)과 막 지운 문서(처리 중인 세트)는 건드리지 않는다.
GRACE = timedelta(hours=1)

type Sessions = async_sessionmaker[AsyncSession]
type Enqueue = Callable[[uuid.UUID], Awaitable[None]]


async def cleanup(
    sessions: Sessions, storage: LocalStorage, enqueue: Enqueue, now: datetime
) -> dict[str, int]:
    counts = {
        "requeued": await _requeue_stuck(sessions, enqueue, now),
        "documents": await _purge_documents(sessions, storage, now),
    }
    async with sessions() as session:
        documents = set(await session.scalars(select(DocumentRow.id)))
        sets = set(await session.scalars(select(BlankSetRow.id)))
    cutoff = now.timestamp() - GRACE.total_seconds()
    removed = await asyncio.to_thread(orphan_paths, storage.root, documents, sets, cutoff)
    deleted = 0
    for path in removed:
        key = path.relative_to(storage.root).as_posix()
        remove = storage.delete_tree if path.is_dir() else storage.delete
        try:
            await asyncio.to_thread(remove, key)
        except OSError:
            # 열려 있는 파일(Windows)이나 그 사이에 사라진 파일 하나로 정리 전체를 멈추지 않는다.
            logger.warning("주인 없는 파일 삭제 실패 %s, 다음 실행으로 미룸", key, exc_info=True)
        else:
            deleted += 1
    counts["orphans"] = deleted
    # 이 줄이 1시간 넘게 없으면 스케줄러가 멈춘 것이다(ADR-011 결과).
    logger.info("정리 작업 끝 %s", counts)
    return counts


async def _requeue_stuck(sessions: Sessions, enqueue: Enqueue, now: datetime) -> int:
    async with sessions() as session:
        stuck = list(
            await session.scalars(
                select(BlankSetRow.id).where(
                    or_(
                        (BlankSetRow.status == "running")
                        & (BlankSetRow.updated_at < now - STUCK_AFTER),
                        (BlankSetRow.status == "queued")
                        & (BlankSetRow.updated_at < now - QUEUED_STUCK_AFTER),
                    )
                )
            )
        )
    requeued = 0
    for set_id in stuck:
        # 쪽지가 아직 있었다면 한 번 더 도는데, 워커는 끝 상태면 바로 끝나고 겹친 실행은
        # 세트 행 잠금으로 차례로 돈다(run.py).
        try:
            await enqueue(set_id)
        except Exception:
            # Redis가 죽었으면 나머지도 실패한다. 파일 정리는 계속하고 다음 실행이 다시 한다.
            logger.warning("멈춘 세트 다시 등록 실패, 다음 실행으로 미룸", exc_info=True)
            break
        requeued += 1
    return requeued


def _purgeable(now: datetime) -> ColumnElement[bool]:
    """지워도 되는 문서: 삭제 표시한 지 유예가 지났거나, 만든 지 유예가 지났는데 세트가 없다."""
    has_set = exists().where(BlankSetRow.document_id == DocumentRow.id)
    return or_(
        DocumentRow.deleted_at < now - GRACE,
        (DocumentRow.created_at < now - GRACE) & ~has_set,
    )


async def _purge_documents(sessions: Sessions, storage: LocalStorage, now: datetime) -> int:
    async with sessions() as session:
        targets = list(await session.scalars(select(DocumentRow.id).where(_purgeable(now))))
    purged = 0
    for document_id in targets:
        if await _purge_document(sessions, storage, document_id, now):
            purged += 1
    return purged


async def _purge_document(
    sessions: Sessions, storage: LocalStorage, document_id: uuid.UUID, now: datetime
) -> bool:
    """문서 하나를 행·파일째 지운다. 고른 뒤 조건이 깨졌으면 건드리지 않고 False."""
    async with sessions() as session:
        # 고른 뒤 조건이 깨졌을 수 있다: 세트 없이 남은 옛 문서에 같은 PDF를 다시 올리면 문서가
        # 재사용되고 새 세트가 붙는다. 행을 잠근 뒤(잠그면 그 문서에 세트를 붙이는 쪽이 기다린다)
        # 조건을 다시 보고, 깨졌으면 건드리지 않는다. 잠금과 재확인은 문장을 나눠야 재확인이 최신
        # 상태를 본다.
        await session.scalar(
            select(DocumentRow.id).where(DocumentRow.id == document_id).with_for_update()
        )
        still = await session.scalar(
            select(DocumentRow.id).where(DocumentRow.id == document_id, _purgeable(now))
        )
        if still is None:
            await session.rollback()
            return False
        sets = select(BlankSetRow.id).where(BlankSetRow.document_id == document_id)
        await session.execute(delete(BlankRow).where(BlankRow.set_id.in_(sets)))
        await session.execute(delete(BlankSetPageRow).where(BlankSetPageRow.set_id.in_(sets)))
        # llm_calls.set_id는 외래 키가 비운다(ON DELETE SET NULL). 비용 기록은 남긴다.
        await session.execute(delete(BlankSetRow).where(BlankSetRow.document_id == document_id))
        await session.execute(delete(PageRow).where(PageRow.document_id == document_id))
        await session.execute(delete(DocumentRow).where(DocumentRow.id == document_id))
        await session.commit()
    try:
        await asyncio.to_thread(storage.delete_tree, f"documents/{document_id}")
    except OSError:
        # 행은 이미 지웠다. 남은 폴더는 다음 실행이 "주인 없는 파일"로 지운다.
        logger.warning("문서 폴더 삭제 실패 %s, 다음 실행으로 미룸", document_id, exc_info=True)
    return True


def orphan_paths(
    root: Path, documents: set[uuid.UUID], sets: set[uuid.UUID], cutoff: float
) -> list[Path]:
    """DB 행이 없고 cutoff(유닉스 시각)보다 오래된 문서 폴더·세트 폴더, 남은 임시 파일.

    폴더는 안의 파일이 하나라도 cutoff 뒤에 바뀌었으면 남긴다(지금 쓰는 중일 수 있다).
    """
    # ponytail: 실행마다 저장소 전체와 id 전체를 훑는다. 시연 기기 규모에서는 충분하다.
    found: list[Path] = []
    for folder in sorted((root / "documents").glob("*")):
        known = _uuid(folder.name) in documents
        if not known and _older(folder, cutoff):
            found.append(folder)
            continue
        if known:
            found += [
                s
                for s in sorted((folder / "blank_sets").glob("*"))
                if _uuid(s.name) not in sets and _older(s, cutoff)
            ]
            # put이 쓰다 죽으면 남는 임시 파일(LocalStorage.put)
            found += [t for t in sorted(folder.rglob(".*.tmp")) if _older(t, cutoff)]
    return found


def _uuid(name: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(name)
    except ValueError:
        return None


def _mtime(path: Path) -> float | None:
    """마지막 수정 시각. 워커가 그 사이에 옮기거나 지운 파일이면 None(os.replace와 겹침)."""
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None


def _older(path: Path, cutoff: float) -> bool:
    """path와 그 아래 모든 파일이 cutoff보다 오래됐는가. 훑는 사이에 사라진 것은 건너뛴다."""
    times = [_mtime(path)] + [_mtime(p) for p in path.rglob("*")]
    seen = [t for t in times if t is not None]
    # 경로 자신이 사라졌으면 지울 것이 없다.
    return times[0] is not None and max(seen) < cutoff
