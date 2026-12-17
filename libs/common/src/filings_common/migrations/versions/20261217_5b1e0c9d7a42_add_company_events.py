"""add company_events: each company's filing timeline, for the timeline model (ADR-0024, phase 3)

Discovery records the filings in a company's own list that the timeline counts, the parser each
Form 4's event with its details, and a one-time seed the history before production from SEC's
bulk files. Empty until then; nothing reads it yet.

Revision ID: 5b1e0c9d7a42
Revises: 8e719488e543
Create Date: 2026-12-17 19:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b1e0c9d7a42"
down_revision: str | Sequence[str] | None = "8e719488e543"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MARKS = ("trade", "role", "value", "holdings", "plan", "late", "owners")


def upgrade() -> None:
    op.create_table(
        "company_events",
        sa.Column("cik", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("accession_no", sa.Text(), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timed_by_date", sa.Boolean(), server_default=sa.false(), nullable=False),
        *(sa.Column(name, sa.SmallInteger(), server_default="0", nullable=False) for name in MARKS),
        sa.Column(
            "source",
            sa.Enum(
                "filing list",
                "form 4",
                "dataset",
                name="event_source",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("cik", "accession_no", "token", name=op.f("pk_company_events")),
    )
    op.create_index("ix_company_events_cik_at", "company_events", ["cik", "at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_company_events_cik_at", table_name="company_events")
    op.drop_table("company_events")
