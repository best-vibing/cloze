"""DB 세팅 확인. DB가 필요한 테스트는 로컬에 DB가 없으면 건너뛰고, CI에서는 실패시킨다."""

import ast
import asyncio
import importlib
import os
import pkgutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

import cloze.infra.db
from cloze.config import load_settings
from cloze.infra.db import Base, make_engine, make_sessionmaker

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
ALEMBIC_ENV = Path(cloze.infra.db.__file__).parent / "migrations" / "env.py"
# blank_sets.fallback_reason(#148) 바로 앞 리비전.
FALLBACK_REASON_DOWN = "4c8f2a6d1e57"


def test_migrations_have_single_head() -> None:
    # 두 사람이 같은 부모에서 마이그레이션을 만들면 head가 둘이 된다. 머지 전에 CI에서 잡는다.
    heads = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads()
    assert len(heads) == 1, (
        f"마이그레이션 head가 {len(heads)}개: {heads}. `alembic merge heads`로 합친다"
    )


def _imported_modules(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {f"{node.module}.{alias.name}" for alias in node.names}
    return names


def test_alembic_env_imports_every_table_module() -> None:
    # env.py가 테이블 모듈을 불러오지 않으면 autogenerate가 그 테이블을 못 본다(#82).
    for module in pkgutil.iter_modules(cloze.infra.db.__path__, "cloze.infra.db."):
        importlib.import_module(module.name)
    table_modules = {mapper.class_.__module__ for mapper in Base.registry.mappers}
    assert "blanks" in Base.metadata.tables
    missing = table_modules - _imported_modules(ALEMBIC_ENV)
    assert not missing, f"migrations/env.py에 import를 더한다: {sorted(missing)}"


async def _select_one() -> int:
    engine = make_engine(load_settings())
    try:
        async with make_sessionmaker(engine)() as session:
            value: int = (await session.execute(text("SELECT 1"))).scalar_one()
            return value
    finally:
        await engine.dispose()


def test_session_reaches_db() -> None:
    try:
        # Windows 기본 이벤트 루프(Proactor)는 psycopg 비동기 모드를 지원하지 않는다.
        result = asyncio.run(_select_one(), loop_factory=asyncio.SelectorEventLoop)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")
    assert result == 1


def _fallback_reason_column(url: str) -> bool:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            columns = inspect(connection).get_columns("blank_sets")
    finally:
        engine.dispose()
    return any(column["name"] == "fallback_reason" for column in columns)


def _alembic(*args: str) -> None:
    # 따로 띄운다. 같은 프로세스에서 돌리면 env.py의 fileConfig가 이미 있는 로거를 꺼서
    # 뒤에 도는 caplog 테스트가 로그를 받지 못한다.
    result = subprocess.run(  # noqa: S603  # 고정된 인자로 이 저장소의 alembic만 실행한다
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-1000:]


def test_fallback_reason_migration_downgrades_and_upgrades() -> None:
    # #148: 마지막 마이그레이션을 되돌렸다가 다시 올린다. 끝나면 DB는 다시 head다.
    url = load_settings().database_url.get_secret_value()
    try:
        _fallback_reason_column(url)
    except OperationalError:
        if os.environ.get("CI"):
            raise
        pytest.skip("로컬 DB가 없다: docker compose up -d postgres")
    _alembic("upgrade", "head")
    assert _fallback_reason_column(url)
    _alembic("downgrade", FALLBACK_REASON_DOWN)
    try:
        assert not _fallback_reason_column(url)
    finally:
        _alembic("upgrade", "head")
    assert _fallback_reason_column(url)
