"""Add email_sends and notifications.retry_at

email_sends logs each alert email sent, for the daily limits (ADR-0012, "Retries and email
limits"). It starts with the past day's emails, so the limit holds across the deploy.
notifications.retry_at says when a pending alert is due again; alerts pending now are due at once.

Revision ID: c3a7e15d9b20
Revises: 9a4c1f7e2d05
Create Date: 2026-12-31

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3a7e15d9b20"
down_revision: str | None = "9a4c1f7e2d05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "email_sends",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "sent_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_email_sends")),
    )
    op.create_index("ix_email_sends_sent_at", "email_sends", ["sent_at"])
    op.execute(
        "INSERT INTO email_sends (user_id, sent_at)"
        " SELECT s.user_id, n.sent_at FROM notifications n"
        " JOIN subscriptions s ON s.id = n.subscription_id"
        " WHERE s.channel = 'email' AND n.status = 'sent' AND n.sent_at >= now() - interval '1 day'"
    )
    op.add_column("notifications", sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE notifications SET retry_at = now() WHERE status = 'pending'")
    op.create_index(
        "ix_notifications_pending",
        "notifications",
        ["retry_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_pending", table_name="notifications")
    op.drop_column("notifications", "retry_at")
    op.drop_index("ix_email_sends_sent_at", table_name="email_sends")
    op.drop_table("email_sends")
