"""Add unusual-only alerts: subscriptions.unusual_only

An alert can ask for only the filings the timeline model found unusual for their company
(ADR-0024, "Phase 4: unusual filings"). With it, an alert needs no company and no query: every
unusual filing on the watchlist (check "subject"). Existing alerts get false and are unchanged.
Downgrading deletes the unusual-only alerts without a company or query first, which the old
schema can't hold.

Revision ID: fabb8b5920d8
Revises: 7c2d9e1f4b63
Create Date: 2026-12-18 21:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "fabb8b5920d8"
down_revision: str | Sequence[str] | None = "7c2d9e1f4b63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("unusual_only", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.drop_constraint(op.f("ck_subscriptions_subject"), "subscriptions", type_="check")
    op.create_check_constraint(
        op.f("ck_subscriptions_subject"),
        "subscriptions",
        "cik IS NOT NULL OR query IS NOT NULL OR unusual_only",
    )


def downgrade() -> None:
    op.execute("DELETE FROM subscriptions WHERE cik IS NULL AND query IS NULL")
    op.drop_constraint(op.f("ck_subscriptions_subject"), "subscriptions", type_="check")
    op.create_check_constraint(
        op.f("ck_subscriptions_subject"), "subscriptions", "cik IS NOT NULL OR query IS NOT NULL"
    )
    op.drop_column("subscriptions", "unusual_only")
