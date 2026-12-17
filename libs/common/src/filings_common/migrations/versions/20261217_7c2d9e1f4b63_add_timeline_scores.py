"""add timeline_scores: how unusual each filing was for its company (ADR-0024, phase 3)

Revision ID: 7c2d9e1f4b63
Revises: 5b1e0c9d7a42
Create Date: 2026-12-17

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c2d9e1f4b63"
down_revision: str | None = "5b1e0c9d7a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "timeline_scores",
        sa.Column("accession_no", sa.Text(), nullable=False),
        sa.Column("cik", sa.BigInteger(), nullable=False),
        sa.Column("model_sha256", sa.Text(), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("surprise", sa.Float(), nullable=False),
        sa.Column("expected_per_year", sa.Float(), nullable=False),
        sa.Column("percentile", sa.Float(), nullable=True),
        sa.Column("compared_with", sa.Integer(), nullable=False),
        sa.Column("details_surprise", sa.Float(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "scored_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["accession_no"], ["filings.accession_no"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("accession_no"),
    )


def downgrade() -> None:
    op.drop_table("timeline_scores")
