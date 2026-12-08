"""filing alerts: who is told about a new filing, when, and only once

A filing the sync worker finds as news goes to everyone who has its company
(`user_company_access`): by email as it is filed on Iix and IIx, in a daily
digest on Free. See packages/db/parallx_db/alerts.py.

* `filings.news_at` — when a poll or sweep found the filing as news; null for
  history a backfill indexed. `filings.fanned_out_at` — when its deliveries
  were queued.
* `alert_preferences` — per user: email alerts on or off, the digest's time
  and time zone, the unsubscribe token, the last and the next digest.
* `alert_deliveries` — one row per user per filing, ever. The unique
  constraint is what makes a filing reach a person once, across retries,
  restarts and two workers running at once.
* `alert_emails` — the outbox: each email as composed, sent once. A delivery
  is attached to one email and never to another.
* `plans.entitlements.filing_alerts` — "instant" for Iix and IIx, "digest" for
  Free. The worker and the API read it; neither decides by plan name.

Revision ID: 0019
Revises: 0018
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("filings", sa.Column("news_at", TS))
    op.add_column("filings", sa.Column("fanned_out_at", TS))
    # the fan-out's queue: news not yet given to anyone
    op.create_index("ix_filings_news_pending", "filings", ["news_at"],
                    postgresql_where=sa.text("news_at is not null and fanned_out_at is null"))

    op.create_table(
        "alert_preferences",
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("digest_time", sa.Time, nullable=False, server_default="07:00"),
        sa.Column("timezone", sa.String(64), nullable=False,
                  server_default="America/New_York"),
        sa.Column("unsubscribe_token", sa.String(64), nullable=False),
        sa.Column("last_digest_at", TS),
        sa.Column("next_digest_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("unsubscribe_token",
                            name=op.f("uq_alert_preferences_unsubscribe_token")),
    )
    op.create_index("ix_alert_preferences_next_digest_at", "alert_preferences",
                    ["next_digest_at"])

    op.create_table(
        "alert_emails",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("to_address", sa.String(255), nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.SmallInteger, nullable=False, server_default="0"),
        sa.Column("maybe_sent", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("transport", sa.String(16)),
        sa.Column("provider_id", sa.String(255)),
        sa.Column("error", sa.Text),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("claimed_at", TS),
        sa.Column("sent_at", TS),
        sa.Column("next_attempt_at", TS),
        sa.UniqueConstraint("key", name=op.f("uq_alert_emails_key")),
        sa.CheckConstraint("kind in ('instant','digest')", name=op.f("ck_alert_emails_kind")),
        sa.CheckConstraint("status in ('queued','sending','sent','failed','unconfirmed')",
                           name=op.f("ck_alert_emails_status")),
    )
    op.create_index("ix_alert_emails_user_id", "alert_emails", ["user_id"])
    op.create_index("ix_alert_emails_pending", "alert_emails", ["id"],
                    postgresql_where=sa.text("status in ('queued','sending')"))

    op.create_table(
        "alert_deliveries",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filing_id", sa.BigInteger,
                  sa.ForeignKey("filings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(8), nullable=False, server_default="queued"),
        sa.Column("reason", sa.String(24)),
        sa.Column("email_id", sa.BigInteger,
                  sa.ForeignKey("alert_emails.id", ondelete="SET NULL")),
        sa.Column("queued_at", TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "filing_id",
                            name=op.f("uq_alert_deliveries_user_id_filing_id")),
        sa.CheckConstraint("mode in ('instant','digest')",
                           name=op.f("ck_alert_deliveries_mode")),
        sa.CheckConstraint("status in ('queued','emailed','skipped')",
                           name=op.f("ck_alert_deliveries_status")),
    )
    op.create_index("ix_alert_deliveries_queued", "alert_deliveries", ["mode", "user_id"],
                    postgresql_where=sa.text("status = 'queued'"))
    op.create_index("ix_alert_deliveries_email_id", "alert_deliveries", ["email_id"])

    # who gets alerts as they are filed. Plain SQL, so `alembic upgrade --sql`
    # (db/schema.sql) renders it too.
    op.execute("UPDATE plans SET entitlements = entitlements || "
               "'{\"filing_alerts\": \"digest\"}'::jsonb WHERE id = 'free'")
    op.execute("UPDATE plans SET entitlements = entitlements || "
               "'{\"filing_alerts\": \"instant\"}'::jsonb WHERE id IN ('investor', 'analyst')")


def downgrade() -> None:
    op.execute("UPDATE plans SET entitlements = entitlements - 'filing_alerts'")
    op.drop_table("alert_deliveries")
    op.drop_table("alert_emails")
    op.drop_table("alert_preferences")
    op.drop_index("ix_filings_news_pending", table_name="filings")
    op.drop_column("filings", "fanned_out_at")
    op.drop_column("filings", "news_at")
