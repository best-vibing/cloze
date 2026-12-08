"""documents (owner_id, filename) 부분 고유 인덱스

이미 같은 이름으로 들어간 문서가 있으면 인덱스를 만들 수 없다. 먼저 이름을 NFC로 맞추고
(업로드도 NFC로 맞춘다), 사용자마다 가장 먼저 올린 문서는 그 이름을 두고, 나머지에
`강의 (1).pdf`처럼 비어 있는 번호를 붙인다.

Revision ID: 8d2f4b6a1c93
Revises: 3f8a6c1d2b7e
Create Date: 2026-12-05 10:00:00.000000
"""

import itertools
import posixpath
import unicodedata
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "8d2f4b6a1c93"
down_revision: str | Sequence[str] | None = "3f8a6c1d2b7e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTIVE = sa.text("deleted_at IS NULL")


def _numbered(filename: str, n: int) -> str:
    # 마이그레이션은 그때의 동작을 고정해 둔다. 앱 코드(numbered_filename)를 불러 쓰지 않는다.
    stem, ext = posixpath.splitext(filename)
    if len(ext) > 16:
        stem, ext = filename, ""
    suffix = f" ({n})"
    return stem[: 255 - len(suffix) - len(ext)] + suffix + ext


def _renames(rows: Sequence[sa.Row[Any]]) -> dict[object, str]:
    """(id, owner_id, filename) 행을 오래된 순으로 받아, 이름을 바꿀 문서 ID → 새 이름."""
    named = [(r.id, r.owner_id, unicodedata.normalize("NFC", r.filename)) for r in rows]
    taken = {(owner, name) for _, owner, name in named}
    seen: set[tuple[object, str]] = set()
    renames: dict[object, str] = {}
    for (document_id, owner, name), row in zip(named, rows, strict=True):
        if (owner, name) in seen:
            name = next(
                _numbered(name, n)
                for n in itertools.count(1)
                if (owner, _numbered(name, n)) not in taken
            )
            taken.add((owner, name))
        seen.add((owner, name))
        if name != row.filename:
            renames[document_id] = name
    return renames


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, owner_id, filename FROM documents WHERE deleted_at IS NULL"
            " ORDER BY created_at, id"
        )
    ).all()
    for document_id, filename in _renames(rows).items():
        bind.execute(
            sa.text("UPDATE documents SET filename = :filename WHERE id = :id"),
            {"filename": filename, "id": document_id},
        )
    op.create_index(
        "uq_documents_owner_id_filename_active",
        "documents",
        ["owner_id", "filename"],
        unique=True,
        postgresql_where=_ACTIVE,
    )


def downgrade() -> None:
    # 번호를 붙인 이름은 되돌리지 않는다. 원래 이름을 따로 남겨 두지 않았다.
    op.drop_index(
        "uq_documents_owner_id_filename_active",
        table_name="documents",
        postgresql_where=_ACTIVE,
    )
