"""llm_calls keep rows when a set is deleted

Revision ID: 3c9a1f6e2b70
Revises: 4c8f2a6d1e57
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3c9a1f6e2b70"
down_revision: str | Sequence[str] | None = "4c8f2a6d1e57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK = "fk_llm_calls_set_id_blank_sets"


def upgrade() -> None:
    op.alter_column("llm_calls", "set_id", existing_type=sa.Uuid(), nullable=True)
    op.drop_constraint(FK, "llm_calls", type_="foreignkey")
    op.create_foreign_key(FK, "llm_calls", "blank_sets", ["set_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint(FK, "llm_calls", type_="foreignkey")
    op.create_foreign_key(FK, "llm_calls", "blank_sets", ["set_id"], ["id"])
    op.execute("DELETE FROM llm_calls WHERE set_id IS NULL")
    op.alter_column("llm_calls", "set_id", existing_type=sa.Uuid(), nullable=False)
