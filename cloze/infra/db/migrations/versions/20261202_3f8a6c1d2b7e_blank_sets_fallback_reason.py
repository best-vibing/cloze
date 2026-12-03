"""blank_sets.fallback_reason

Revision ID: 3f8a6c1d2b7e
Revises: 4c8f2a6d1e57
Create Date: 2026-12-02 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f8a6c1d2b7e"
down_revision: str | Sequence[str] | None = "4c8f2a6d1e57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("blank_sets", sa.Column("fallback_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_blank_sets_fallback_reason"),
        "blank_sets",
        "fallback_reason IN ('llm_quota', 'llm_unavailable')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_blank_sets_fallback_reason"), "blank_sets", type_="check")
    op.drop_column("blank_sets", "fallback_reason")
