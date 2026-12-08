"""blanks.near_variants

Revision ID: 8d1e4b7c2a90
Revises: 8d2f4b6a1c93
Create Date: 2026-12-05 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "8d1e4b7c2a90"
down_revision: str | Sequence[str] | None = "8d2f4b6a1c93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 페이지 글에 없는 변형 답(near로만 채점). 기존 행은 빈 배열로 채운다.
    op.add_column(
        "blanks",
        sa.Column(
            "near_variants", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("blanks", "near_variants")
