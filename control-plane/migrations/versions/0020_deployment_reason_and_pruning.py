"""record why a release exists and when retention pruned it

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("deployment", sa.Column("reason", sa.String(length=32), nullable=True))
    op.add_column(
        "deployment", sa.Column("pruned_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("deployment", "pruned_at")
    op.drop_column("deployment", "reason")
