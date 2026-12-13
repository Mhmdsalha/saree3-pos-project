"""Stored store-local date on stock movements, and read-only semantic views for the AI layer.

الـ views هي الطبقة الوحيدة التي يراها الـ AI: بلا كلمات سر ولا توكنات ولا أرقام هواتف،
وتستخدم التاريخ المحلي المخزّن. التوثيق: ai/semantic/schema_doc.md

Revision ID: 0003_ai_semantic_views
Revises: 0002_hardening_and_ledger
Create Date: 2026-12-13
"""
from datetime import timezone
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op
from services.timezone_service import LOCAL_TIMEZONE

revision: str = "0003_ai_semantic_views"
down_revision: Union[str, Sequence[str], None] = "0002_hardening_and_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# العلاقة بين الفاتورة والزبون هي رقم الهاتف فقط؛ جدول customers يخزّنه أرقاماً بلا رموز
_CUSTOMER_JOIN = (
    "LEFT JOIN customers cu ON cu.phone_number = "
    "REPLACE(REPLACE(REPLACE(i.customer_phone, '+', ''), '-', ''), ' ', '')"
)
_SIGNED_QTY = "CASE WHEN m.movement_type IN ('sale', 'adjustment_out', 'writeoff') THEN -m.quantity ELSE m.quantity END"

VIEWS: dict[str, str] = {
    "v_sales_lines": f"""
        SELECT l.*, l.qty - l.returned_qty AS net_qty
        FROM (
            SELECT ii.id                                   AS line_id,
                   i.id                                    AS invoice_id,
                   i.business_date                         AS sold_date,
                   i.created_at                            AS sold_at_utc,
                   CAST(strftime('%w', i.business_date) AS INTEGER) AS weekday,
                   p.id                                    AS product_id,
                   p.name                                  AS product_name,
                   p.barcode                               AS barcode,
                   c.id                                    AS category_id,
                   c.name                                  AS category,
                   p.unit                                  AS unit,
                   p.is_weighted                           AS is_weighted,
                   ii.quantity                             AS qty,
                   COALESCE((SELECT SUM(ri.quantity) FROM invoice_return_items ri
                             WHERE ri.invoice_item_id = ii.id), 0) AS returned_qty,
                   ii.price                                AS unit_price,
                   ii.subtotal                             AS line_total,
                   p.buy_price                             AS current_unit_cost,
                   i.cashier_id                            AS cashier_id,
                   u.name                                  AS cashier_name,
                   cu.id                                   AS customer_id,
                   i.payment_method                        AS payment_method,
                   i.is_paid                               AS is_paid
            FROM invoice_items ii
            JOIN invoices i        ON i.id = ii.invoice_id AND COALESCE(i.is_cancelled, 0) = 0
            JOIN products p        ON p.id = ii.product_id
            LEFT JOIN categories c ON c.id = p.category_id
            LEFT JOIN users u      ON u.id = i.cashier_id
            {_CUSTOMER_JOIN}
        ) l
    """,
    "v_invoices": f"""
        SELECT i.id                                    AS invoice_id,
               i.business_date                         AS sold_date,
               i.created_at                            AS created_at_utc,
               i.cashier_id                            AS cashier_id,
               u.name                                  AS cashier_name,
               cu.id                                   AS customer_id,
               COALESCE(i.customer_name, cu.customer_name) AS customer_name,
               i.payment_method                        AS payment_method,
               i.total                                 AS gross_total,
               i.discount                              AS discount,
               i.final_total                           AS final_total,
               COALESCE(i.returned_amount, 0)          AS returned_amount,
               i.final_total - COALESCE(i.returned_amount, 0) AS net_total,
               COALESCE(i.is_paid, 1)                  AS is_paid,
               COALESCE(i.is_cancelled, 0)             AS is_cancelled,
               i.cancelled_at                          AS cancelled_at_utc,
               i.cancelled_by                          AS cancelled_by,
               i.cancel_reason                         AS cancel_reason,
               (SELECT COUNT(*) FROM invoice_items x WHERE x.invoice_id = i.id) AS lines_count
        FROM invoices i
        LEFT JOIN users u ON u.id = i.cashier_id
        {_CUSTOMER_JOIN}
    """,
    "v_returns": """
        SELECT r.id                                    AS return_id,
               r.business_date                         AS return_date,
               r.created_at                            AS returned_at_utc,
               r.original_invoice_id                   AS invoice_id,
               i.business_date                         AS sold_date,
               CAST(julianday(r.business_date) - julianday(i.business_date) AS INTEGER) AS days_after_sale,
               ri.product_id                           AS product_id,
               p.name                                  AS product_name,
               ri.quantity                             AS qty,
               ri.subtotal                             AS refund_amount,
               r.refund_method                         AS refund_method,
               r.reason                                AS reason,
               r.cashier_id                            AS cashier_id,
               u.name                                  AS cashier_name,
               i.cashier_id                            AS sold_by_cashier_id
        FROM invoice_return_items ri
        JOIN invoice_returns r ON r.id = ri.return_id
        JOIN invoices i        ON i.id = r.original_invoice_id
        LEFT JOIN products p   ON p.id = ri.product_id
        LEFT JOIN users u      ON u.id = r.cashier_id
    """,
    "v_stock": """
        SELECT p.id                                    AS product_id,
               p.name                                  AS product_name,
               p.barcode                               AS barcode,
               c.name                                  AS category,
               s.name                                  AS default_supplier,
               p.unit                                  AS unit,
               p.is_weighted                           AS is_weighted,
               COALESCE(p.stock, 0)                    AS stock,
               COALESCE(p.min_stock, 0)                AS min_stock,
               p.buy_price                             AS unit_cost,
               p.price                                 AS unit_price,
               CASE WHEN p.price > 0 THEN ROUND((p.price - COALESCE(p.buy_price, 0)) * 100.0 / p.price, 1) END
                                                       AS margin_pct,
               ROUND(COALESCE(p.stock, 0) * COALESCE(p.buy_price, 0), 2) AS stock_value_cost,
               CASE WHEN COALESCE(p.stock, 0) <= 0 THEN 'out'
                    WHEN p.stock <= COALESCE(p.min_stock, 0) THEN 'low'
                    ELSE 'ok' END                      AS stock_status,
               date(COALESCE((SELECT MIN(b.expiry_date) FROM product_batches b
                              WHERE b.product_id = p.id AND b.available_quantity > 0), p.expiry_date))
                                                       AS nearest_expiry_date
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        LEFT JOIN suppliers s  ON s.id = p.default_supplier_id
        WHERE COALESCE(p.is_active, 1) = 1
    """,
    "v_product_daily_sales": """
        SELECT product_id, product_name, category, sold_date,
               SUM(qty)        AS qty_sold,
               SUM(net_qty)    AS net_qty_sold,
               SUM(line_total) AS revenue,
               COUNT(DISTINCT invoice_id) AS invoices_count
        FROM v_sales_lines
        GROUP BY product_id, product_name, category, sold_date
    """,
    # الأيام تأتي من البيع والإرجاع معاً: يوم فيه مرتجعات بلا مبيعات لا يختفي
    "v_daily_sales": """
        SELECT sold_date,
               SUM(invoices_count)  AS invoices_count,
               SUM(gross_sales)     AS gross_sales,
               SUM(discounts)       AS discounts,
               SUM(sales_total)     AS sales_total,
               SUM(unpaid_total)    AS unpaid_total,
               SUM(returns_total)   AS returns_total,
               SUM(sales_total) - SUM(returns_total) AS net_sales,
               SUM(cancelled_count) AS cancelled_count
        FROM (
            SELECT business_date AS sold_date, 1 AS invoices_count, total AS gross_sales, discount AS discounts,
                   final_total AS sales_total, CASE WHEN is_paid = 0 THEN final_total ELSE 0 END AS unpaid_total,
                   0 AS returns_total, 0 AS cancelled_count
            FROM invoices WHERE COALESCE(is_cancelled, 0) = 0
            UNION ALL
            SELECT business_date, 0, 0, 0, 0, 0, 0, 1 FROM invoices WHERE is_cancelled = 1
            UNION ALL
            SELECT business_date, 0, 0, 0, 0, 0, total_refunded, 0 FROM invoice_returns
        )
        GROUP BY sold_date
    """,
    "v_customer_debts": f"""
        SELECT cu.id                                    AS customer_id,
               COALESCE(cu.customer_name, MAX(i.customer_name), 'بدون اسم') AS customer_name,
               COUNT(i.id)                              AS unpaid_invoices,
               ROUND(SUM(i.final_total - COALESCE(i.returned_amount, 0)), 2) AS debt,
               MIN(i.business_date)                     AS oldest_unpaid_date
        FROM invoices i
        {_CUSTOMER_JOIN}
        WHERE i.is_paid = 0 AND COALESCE(i.is_cancelled, 0) = 0
        GROUP BY cu.id, CASE WHEN cu.id IS NULL THEN COALESCE(i.customer_name, '') END
        HAVING SUM(i.final_total - COALESCE(i.returned_amount, 0)) > 0.005
    """,
    "v_stock_movements": f"""
        SELECT m.id                                     AS movement_id,
               m.business_date                          AS movement_date,
               m.created_at                             AS created_at_utc,
               m.product_id                             AS product_id,
               p.name                                   AS product_name,
               m.movement_type                          AS movement_type,
               {_SIGNED_QTY}                            AS qty_delta,
               ROUND(SUM({_SIGNED_QTY}) OVER (
                   PARTITION BY m.product_id ORDER BY m.created_at, m.id
                   ROWS UNBOUNDED PRECEDING), 3)        AS balance_after,
               m.unit_cost                              AS unit_cost,
               m.reference_type                         AS reference_type,
               m.reference_id                           AS reference_id,
               m.created_by                             AS user_id,
               u.name                                   AS user_name,
               m.reason                                 AS reason
        FROM stock_movements m
        JOIN products p   ON p.id = m.product_id
        LEFT JOIN users u ON u.id = m.created_by
    """,
    "v_purchase_lines": """
        SELECT pu.id                                    AS purchase_id,
               date(pu.purchase_date)                   AS purchase_date,
               (SELECT MIN(m.business_date) FROM stock_movements m
                WHERE m.reference_type = 'purchase' AND m.reference_id = pu.id) AS received_date,
               pu.invoice_number                        AS supplier_invoice_number,
               s.id                                     AS supplier_id,
               s.name                                   AS supplier_name,
               pi.product_id                            AS product_id,
               p.name                                   AS product_name,
               pi.quantity                              AS qty,
               pi.purchase_price                        AS unit_cost,
               pi.line_total                            AS line_total,
               date(pi.expiry_date)                     AS expiry_date
        FROM purchase_items pi
        JOIN purchases pu ON pu.id = pi.purchase_id AND pu.status = 'confirmed'
        JOIN suppliers s  ON s.id = pu.supplier_id
        JOIN products p   ON p.id = pi.product_id
    """,
}


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def _drop_views() -> None:
    for name in reversed(list(VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")


def upgrade() -> None:
    bind = op.get_bind()
    op.add_column("stock_movements", sa.Column("business_date", sa.Date(), nullable=True))
    op.create_index("idx_stock_movements_business_date", "stock_movements", ["business_date"])
    rows = bind.execute(
        sa.select(sa.column("id"), sa.column("created_at", sa.DateTime())).select_from(sa.table("stock_movements"))
    ).all()
    updates = [
        {"row_id": row.id, "day": row.created_at.replace(tzinfo=timezone.utc).astimezone(LOCAL_TIMEZONE).date().isoformat()}
        for row in rows
        if row.created_at is not None
    ]
    if updates:
        bind.execute(text("UPDATE stock_movements SET business_date = :day WHERE id = :row_id"), updates)

    if _is_sqlite():  # الصياغة (strftime, julianday) خاصة بـ SQLite
        _drop_views()
        for name, sql in VIEWS.items():
            op.execute(f"CREATE VIEW {name} AS {sql}")


def downgrade() -> None:
    if _is_sqlite():
        _drop_views()
    op.drop_index("idx_stock_movements_business_date", table_name="stock_movements")
    with op.batch_alter_table("stock_movements") as batch_op:
        batch_op.drop_column("business_date")
