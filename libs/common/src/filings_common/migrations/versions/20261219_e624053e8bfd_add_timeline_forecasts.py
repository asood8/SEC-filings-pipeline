"""add timeline_forecasts (ADR-0024, phase 5) and companies.sic

Revision ID: e624053e8bfd
Revises: fabb8b5920d8
Create Date: 2026-12-19

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e624053e8bfd"
down_revision: str | None = "fabb8b5920d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("companies", sa.Column("sic", sa.Text(), nullable=True))
    op.create_table(
        "timeline_forecasts",
        sa.Column("cik", sa.BigInteger(), nullable=False),
        sa.Column("made_on", sa.Date(), nullable=False),
        sa.Column("made_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model_sha256", sa.Text(), nullable=False),
        sa.Column("method_version", sa.Integer(), nullable=False),
        sa.Column("probabilities", postgresql.JSONB(), nullable=False),
        sa.Column("raw", postgresql.JSONB(), nullable=False),
        sa.Column("stopped", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["cik"], ["companies.cik"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("cik", "made_on"),
    )


def downgrade() -> None:
    op.drop_table("timeline_forecasts")
    op.drop_column("companies", "sic")
