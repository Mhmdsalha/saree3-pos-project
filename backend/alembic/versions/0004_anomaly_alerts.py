"""Alerts for unusual activity, reviewed by the store manager.

Revision ID: 0004_anomaly_alerts
Revises: 0003_ai_semantic_views
Create Date: 2026-12-14
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0004_anomaly_alerts"
down_revision: Union[str, Sequence[str], None] = "0003_ai_semantic_views"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "anomaly_alerts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(120), nullable=False, unique=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id"), nullable=True),
        sa.Column("facts_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(12), server_default="open", nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("notified_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_anomaly_alerts_status_date", "anomaly_alerts", ["status", "business_date"])


def downgrade() -> None:
    op.drop_index("idx_anomaly_alerts_status_date", table_name="anomaly_alerts")
    op.drop_table("anomaly_alerts")
