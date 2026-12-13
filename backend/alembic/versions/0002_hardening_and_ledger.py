"""Token revocation, audit log, invoice cancellation, business_date and a balanced stock ledger.

Revision ID: 0002_hardening_and_ledger
Revises: 0001_flowpos_baseline
Create Date: 2026-12-12
"""
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op
from services.timezone_service import LOCAL_TIMEZONE

revision: str = "0002_hardening_and_ledger"
down_revision: Union[str, Sequence[str], None] = "0001_flowpos_baseline"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def _has_unique(table: str, column: str) -> bool:
    bind = op.get_bind()
    if _is_sqlite():
        # الـ reflection لا يرى UNIQUE المكتوب داخل تعريف العمود في القواعد القديمة
        for row in bind.execute(text(f"PRAGMA index_list('{table}')")).mappings().all():
            if row["unique"]:
                cols = [c["name"] for c in bind.execute(text(f"PRAGMA index_info('{row['name']}')")).mappings()]
                if cols == [column]:
                    return True
        return False
    insp = sa.inspect(bind)
    return any(c["column_names"] == [column] for c in insp.get_unique_constraints(table)) or any(
        ix["unique"] and ix["column_names"] == [column] for ix in insp.get_indexes(table)
    )


def _backfill_business_dates() -> None:
    """يحسب يوم العمل من created_at (UTC) بتوقيت المتجر مع مراعاة التوقيت الصيفي."""
    bind = op.get_bind()
    for table in ("invoices", "invoice_returns"):
        rows = bind.execute(
            sa.select(sa.column("id"), sa.column("created_at", sa.DateTime()))
            .select_from(sa.table(table))
            .where(sa.column("created_at").isnot(None))
        ).all()
        updates = [
            {
                "row_id": row.id,
                "day": row.created_at.replace(tzinfo=timezone.utc).astimezone(LOCAL_TIMEZONE).date().isoformat(),
            }
            for row in rows
        ]
        if updates:
            bind.execute(text(f"UPDATE {table} SET business_date = :day WHERE id = :row_id"), updates)  # noqa: S608


def _balance_ledger() -> None:
    """يضيف رصيداً افتتاحياً للمنتجات التي لا يفسّر سجل الحركات مخزونها الحالي.

    المخزون نفسه لا يتغيّر؛ نضيف فقط الحركة الناقصة، وبعدها مجموع الحركات = المخزون دائماً.
    """
    bind = op.get_bind()
    rows = bind.execute(text("""
        SELECT p.id AS product_id, p.buy_price AS buy_price,
               COALESCE(p.stock, 0) AS stock, COALESCE(m.total, 0) AS ledger, m.first_at AS first_at,
               p.created_at AS created_at
        FROM products p
        LEFT JOIN (
            SELECT product_id, MIN(created_at) AS first_at,
                   SUM(CASE WHEN movement_type IN ('sale', 'adjustment_out', 'writeoff')
                            THEN -quantity ELSE quantity END) AS total
            FROM stock_movements GROUP BY product_id
        ) m ON m.product_id = p.id
    """)).mappings().all()

    def parse(value):
        if value is None or isinstance(value, datetime):
            return value
        return datetime.fromisoformat(str(value))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    movements = sa.table(
        "stock_movements",
        sa.column("product_id", sa.Integer), sa.column("movement_type", sa.String),
        sa.column("quantity", sa.Numeric(10, 3)), sa.column("unit_cost", sa.Numeric(10, 2)),
        sa.column("reference_type", sa.String), sa.column("reason", sa.Text), sa.column("created_at", sa.DateTime),
    )
    inserts = []
    for row in rows:
        diff = round(float(row["stock"]) - float(row["ledger"]), 3)
        if abs(diff) < 0.0005:
            continue
        candidates = [d for d in (parse(row["created_at"]), parse(row["first_at"])) if d is not None]
        inserts.append({
            "product_id": row["product_id"],
            "movement_type": "opening_balance" if diff > 0 else "adjustment_out",
            "quantity": abs(diff),
            "unit_cost": row["buy_price"],
            "reference_type": "manual",
            "reason": "رصيد افتتاحي (ترقية النظام)" if diff > 0 else "تسوية رصيد (ترقية النظام)",
            "created_at": (min(candidates) if candidates else now) if diff > 0 else now,
        })
    if inserts:
        op.bulk_insert(movements, inserts)


def upgrade() -> None:
    op.create_table(
        "revoked_tokens",
        sa.Column("jti", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("jti"),
    )
    op.create_index("idx_revoked_tokens_expires_at", "revoked_tokens", ["expires_at"])

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("action", sa.String(60), nullable=False),
        sa.Column("entity_type", sa.String(40), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=True),
        sa.Column("before_json", sa.Text(), nullable=True),
        sa.Column("after_json", sa.Text(), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_audit_logs_created_at", "audit_logs", ["created_at"])
    op.create_index("idx_audit_logs_entity", "audit_logs", ["entity_type", "entity_id"])
    op.create_index("idx_audit_logs_user_id", "audit_logs", ["user_id"])

    # ADD COLUMN مباشرة بدل batch: لا نعيد بناء جدول الفواتير الذي يحمل بيانات حقيقية
    op.add_column("users", sa.Column("token_version", sa.Integer(), server_default="0", nullable=False))
    if _is_sqlite():
        op.execute(
            "ALTER TABLE invoices ADD COLUMN cancelled_by INTEGER "
            "CONSTRAINT fk_invoices_cancelled_by REFERENCES users (id)"
        )
    else:
        op.add_column("invoices", sa.Column("cancelled_by", sa.Integer(), nullable=True))
        op.create_foreign_key("fk_invoices_cancelled_by", "invoices", "users", ["cancelled_by"], ["id"])
    op.add_column("invoices", sa.Column("cancelled_at", sa.DateTime(), nullable=True))
    op.add_column("invoices", sa.Column("cancel_reason", sa.Text(), nullable=True))
    op.add_column("invoices", sa.Column("business_date", sa.Date(), nullable=True))
    op.create_index("idx_invoices_business_date", "invoices", ["business_date"])
    op.add_column("invoice_returns", sa.Column("business_date", sa.Date(), nullable=True))
    op.create_index("idx_returns_business_date", "invoice_returns", ["business_date"])

    if not _has_unique("invoices", "offline_uuid"):
        duplicates = op.get_bind().execute(text(
            "SELECT COUNT(*) FROM (SELECT offline_uuid FROM invoices WHERE offline_uuid IS NOT NULL "
            "GROUP BY offline_uuid HAVING COUNT(*) > 1) d"
        )).scalar()
        if not duplicates:
            op.create_index("uq_invoices_offline_uuid", "invoices", ["offline_uuid"], unique=True)

    _backfill_business_dates()
    _balance_ledger()


def downgrade() -> None:
    op.drop_index("idx_returns_business_date", table_name="invoice_returns")
    with op.batch_alter_table("invoice_returns") as batch_op:
        batch_op.drop_column("business_date")
    op.drop_index("idx_invoices_business_date", table_name="invoices")
    op.execute("DROP INDEX IF EXISTS uq_invoices_offline_uuid")
    with op.batch_alter_table("invoices") as batch_op:
        if not _is_sqlite():  # في SQLite يسقط القيد مع العمود عند إعادة بناء الجدول
            batch_op.drop_constraint("fk_invoices_cancelled_by", type_="foreignkey")
        for column in ("cancelled_by", "cancelled_at", "cancel_reason", "business_date"):
            batch_op.drop_column(column)
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("token_version")
    op.drop_table("audit_logs")
    op.drop_table("revoked_tokens")
