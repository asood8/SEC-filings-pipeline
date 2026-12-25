"""add timeline_forecasts.errors (ADR-0024, "Rising and falling forecasts")

Revision ID: 9a4c1f7e2d05
Revises: e624053e8bfd
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "9a4c1f7e2d05"
down_revision: str | None = "e624053e8bfd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("timeline_forecasts", sa.Column("errors", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("timeline_forecasts", "errors")
