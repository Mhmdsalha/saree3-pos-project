"""FlowPOS baseline schema (idempotent).

Revision ID: 0001_flowpos_baseline
Revises:
Create Date: 2026-12-12

هذا الـ baseline يمثّل شكل قاعدة FlowPOS كما كان في مايو 2026، ويعمل على حالتين:

1. قاعدة فارغة: ينشئ كل الجداول والفهارس.
2. قاعدة قديمة أنشأها التطبيق سابقاً عبر ``Base.metadata.create_all`` ومساعد التوافق
   (مهما كانت قيمة ``alembic_version`` القديمة): ينشئ فقط الجداول الناقصة، يضيف الأعمدة
   الناقصة، يعيد بناء جدول المنتجات إن كان ``stock`` من نوع INTEGER، ثم ينشئ الفهارس الناقصة.

الـ migrations القديمة محفوظة في ``alembic/legacy_versions`` للمرجع فقط ولا تُحمَّل.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import inspect, text

from alembic import op

revision: str = "0001_flowpos_baseline"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_pending_indexes: list[tuple[str, str, list[str], bool]] = []


def _create_table(name, *columns, **kw):
    if inspect(op.get_bind()).has_table(name):
        return
    op.create_table(name, *columns, **kw)


def _create_index(table, name, columns, unique=False):
    # الفهارس تُنشأ بعد ترقية الأعمدة القديمة، لأن بعضها يعتمد على أعمدة أُضيفت لاحقاً.
    _pending_indexes.append((table, name, list(columns), bool(unique)))


def _flush_indexes():
    bind = op.get_bind()
    insp = inspect(bind)
    for table, name, columns, unique in _pending_indexes:
        existing = {ix["name"] for ix in insp.get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, columns, unique=unique)
    _pending_indexes.clear()


def _repair_dangling_product_fks():
    """يصلح قواعداً أتلفها مساعد التوافق القديم: FKs تشير إلى جدول products_legacy المحذوف.

    في هذه القواعد يفشل كل INSERT في invoice_items وstock_movements وغيرها بـ
    "no such table: main.products_legacy". إعادة التسمية ذهاباً وإياباً تجعل SQLite
    يعيد كتابة كل المراجع إلى products دون لمس البيانات.
    """
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    broken = bind.execute(text(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND sql LIKE '%REFERENCES \"products_legacy\"%'"
    )).scalar()
    if not broken:
        return
    tables = set(inspect(bind).get_table_names())
    if "products_legacy" in tables or "products" not in tables:
        raise RuntimeError("products_legacy ما زال موجوداً: ترقية سابقة لم تكتمل، استعد نسخة احتياطية أولاً")
    bind.execute(text("PRAGMA legacy_alter_table=OFF"))
    bind.execute(text("ALTER TABLE products RENAME TO products_legacy"))
    bind.execute(text("ALTER TABLE products_legacy RENAME TO products"))


def _upgrade_legacy_sqlite():
    """نُقل حرفياً تقريباً من main._ensure_sqlite_compatibility_schema (قبل اعتماد Alembic)."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    insp = inspect(bind)

    bind.execute(text("DROP TABLE IF EXISTS _alembic_tmp_invoice_items"))
    # فهرس مكرر كان يُنشأ بجانب idx_stock_movements_created_at
    bind.execute(text("DROP INDEX IF EXISTS idx_stock_movements_created"))

    products_columns = {col["name"]: col for col in insp.get_columns("products")}
    if "default_supplier_id" not in products_columns:
        bind.execute(text("ALTER TABLE products ADD COLUMN default_supplier_id INTEGER"))
    if "track_expiry" not in products_columns:
        bind.execute(text("ALTER TABLE products ADD COLUMN track_expiry BOOLEAN DEFAULT 0"))
    if "track_batch" not in products_columns:
        bind.execute(text("ALTER TABLE products ADD COLUMN track_batch BOOLEAN DEFAULT 0"))
    if "is_sellable" not in products_columns:
        bind.execute(text("ALTER TABLE products ADD COLUMN is_sellable BOOLEAN DEFAULT 1"))
        bind.execute(text("UPDATE products SET is_sellable = 1 WHERE is_sellable IS NULL"))
    bind.execute(text(
        "UPDATE products SET track_expiry = 1 WHERE expiry_date IS NOT NULL AND COALESCE(track_expiry, 0) = 0"
    ))

    invoices_columns = {col["name"] for col in insp.get_columns("invoices")}
    for column, ddl in (
        ("invoice_sent_to_telegram", "BOOLEAN DEFAULT 0"),
        ("invoice_telegram_sent_at", "DATETIME"),
        ("invoice_telegram_delivery_status", "VARCHAR(20)"),
    ):
        if column not in invoices_columns:
            bind.execute(text(f"ALTER TABLE invoices ADD COLUMN {column} {ddl}"))

    sessions_columns = {col["name"] for col in insp.get_columns("sessions")}
    for column, ddl in (
        ("mobile_bootstrap_token", "VARCHAR(255)"),
        ("mobile_bootstrap_expires_at", "DATETIME"),
    ):
        if column not in sessions_columns:
            bind.execute(text(f"ALTER TABLE sessions ADD COLUMN {column} {ddl}"))

    barcode_col = products_columns.get("barcode")
    stock_col = products_columns.get("stock")
    min_stock_col = products_columns.get("min_stock")
    stock_type = type(stock_col["type"]).__name__ if stock_col else ""
    min_stock_type = type(min_stock_col["type"]).__name__ if min_stock_col else ""
    needs_decimal_stock = stock_type == "INTEGER" or min_stock_type == "INTEGER"
    if (barcode_col and not barcode_col.get("nullable", True)) or needs_decimal_stock:
        # الترتيب مهم: ننشئ جدولاً جديداً ثم نحذف القديم ثم نعيد التسمية. النسخة السابقة كانت
        # تعيد تسمية products نفسه، فيحوّل SQLite كل الـ foreign keys إلى products_legacy.
        # الـ foreign keys مُعطّلة على اتصال الـ migrations (انظر services/db_migrations.py).
        for index_name in (
            "idx_products_barcode", "idx_products_is_active", "idx_products_is_sellable",
            "idx_products_default_supplier", "idx_products_active_sellable_name", "idx_products_category_active",
        ):
            bind.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
        bind.execute(text("""
            CREATE TABLE products_rebuilt (
                id INTEGER NOT NULL PRIMARY KEY,
                barcode VARCHAR(100) UNIQUE,
                name VARCHAR(200) NOT NULL,
                name_en VARCHAR(200),
                category_id INTEGER,
                default_supplier_id INTEGER,
                buy_price NUMERIC(10, 2),
                price NUMERIC(10, 2) NOT NULL,
                stock NUMERIC(10, 3),
                min_stock NUMERIC(10, 3),
                unit VARCHAR(20),
                is_weighted BOOLEAN,
                is_sellable BOOLEAN,
                track_expiry BOOLEAN,
                track_batch BOOLEAN,
                image VARCHAR(500),
                expiry_date DATETIME,
                is_active BOOLEAN,
                created_at DATETIME,
                updated_at DATETIME,
                FOREIGN KEY(category_id) REFERENCES categories (id),
                FOREIGN KEY(default_supplier_id) REFERENCES suppliers (id)
            )
        """))
        bind.execute(text("""
            INSERT INTO products_rebuilt (
                id, barcode, name, name_en, category_id, default_supplier_id,
                buy_price, price, stock, min_stock, unit, is_weighted, is_sellable,
                track_expiry, track_batch, image, expiry_date, is_active,
                created_at, updated_at
            )
            SELECT
                id, barcode, name, name_en, category_id, default_supplier_id,
                buy_price, price, stock, min_stock, unit, is_weighted, COALESCE(is_sellable, 1),
                track_expiry, track_batch, image, expiry_date, is_active,
                created_at, updated_at
            FROM products
        """))
        bind.execute(text("DROP TABLE products"))
        bind.execute(text("ALTER TABLE products_rebuilt RENAME TO products"))


def upgrade() -> None:
    _repair_dangling_product_fks()

    _create_table('categories',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('icon', sa.String(length=50), nullable=True),
    sa.Column('color', sa.String(length=20), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    _create_table('store_profiles',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('store_id', sa.String(length=64), nullable=False),
    sa.Column('store_name', sa.String(length=150), nullable=False),
    sa.Column('country', sa.String(length=100), nullable=False),
    sa.Column('currency', sa.String(length=20), nullable=False),
    sa.Column('store_type', sa.String(length=40), nullable=False),
    sa.Column('logo_path', sa.String(length=500), nullable=True),
    sa.Column('phone', sa.String(length=40), nullable=True),
    sa.Column('address', sa.String(length=255), nullable=True),
    sa.Column('initialized_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('store_id')
    )
    _create_index('store_profiles', 'idx_store_profiles_store_id', ['store_id'], unique=False)

    _create_table('suppliers',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=150), nullable=False),
    sa.Column('phone', sa.String(length=30), nullable=True),
    sa.Column('contact_name', sa.String(length=100), nullable=True),
    sa.Column('address', sa.String(length=255), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('suppliers', 'idx_suppliers_is_active', ['is_active'], unique=False)
    _create_index('suppliers', 'idx_suppliers_name', ['name'], unique=False)

    _create_table('system_settings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(length=100), nullable=False),
    sa.Column('value', sa.Text(), nullable=True),
    sa.Column('description', sa.String(length=255), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('key')
    )
    _create_table('users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('username', sa.String(length=50), nullable=False),
    sa.Column('phone', sa.String(length=20), nullable=True),
    sa.Column('hashed_password', sa.String(length=255), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=True),
    sa.Column('cashier_number', sa.Integer(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('username')
    )
    _create_table('customers',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('customer_name', sa.String(length=120), nullable=True),
    sa.Column('phone_number', sa.String(length=30), nullable=False),
    sa.Column('telegram_chat_id', sa.String(length=50), nullable=True),
    sa.Column('telegram_activation_status', sa.String(length=20), nullable=False),
    sa.Column('telegram_username', sa.String(length=100), nullable=True),
    sa.Column('telegram_activated_at', sa.DateTime(), nullable=True),
    sa.Column('last_activation_token', sa.String(length=120), nullable=True),
    sa.Column('activation_token_expiry', sa.DateTime(), nullable=True),
    sa.Column('last_activation_requested_at', sa.DateTime(), nullable=True),
    sa.Column('pending_cashier_user_id', sa.Integer(), nullable=True),
    sa.Column('pending_session_token', sa.String(length=100), nullable=True),
    sa.Column('activation_error_message', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['pending_cashier_user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('phone_number')
    )
    _create_index('customers', 'idx_customers_phone_number', ['phone_number'], unique=False)
    _create_index('customers', 'idx_customers_telegram_status', ['telegram_activation_status'], unique=False)

    _create_table('invoices',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('cashier_id', sa.Integer(), nullable=True),
    sa.Column('customer_name', sa.String(length=100), nullable=True),
    sa.Column('customer_phone', sa.String(length=20), nullable=True),
    sa.Column('invoice_sent_to_telegram', sa.Boolean(), nullable=True),
    sa.Column('invoice_telegram_sent_at', sa.DateTime(), nullable=True),
    sa.Column('invoice_telegram_delivery_status', sa.String(length=20), nullable=True),
    sa.Column('payment_method', sa.String(length=20), nullable=True),
    sa.Column('total', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('discount', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('tax_rate', sa.Numeric(precision=5, scale=2), nullable=True),
    sa.Column('tax_amount', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('final_total', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('is_cancelled', sa.Boolean(), nullable=True),
    sa.Column('is_paid', sa.Boolean(), nullable=True),
    sa.Column('is_returned', sa.Boolean(), nullable=True),
    sa.Column('returned_amount', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('offline_uuid', sa.String(length=50), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['cashier_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('offline_uuid')
    )
    _create_index('invoices', 'idx_invoices_cancelled_created', ['is_cancelled', 'created_at'], unique=False)
    _create_index('invoices', 'idx_invoices_cashier_created', ['cashier_id', 'created_at'], unique=False)
    _create_index('invoices', 'idx_invoices_cashier_id', ['cashier_id'], unique=False)
    _create_index('invoices', 'idx_invoices_created_at', ['created_at'], unique=False)
    _create_index('invoices', 'idx_invoices_is_cancelled', ['is_cancelled'], unique=False)
    _create_index('invoices', 'idx_invoices_is_paid', ['is_paid'], unique=False)
    _create_index('invoices', 'idx_invoices_payment_created', ['payment_method', 'created_at'], unique=False)

    _create_table('products',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('barcode', sa.String(length=100), nullable=True),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_en', sa.String(length=200), nullable=True),
    sa.Column('category_id', sa.Integer(), nullable=True),
    sa.Column('default_supplier_id', sa.Integer(), nullable=True),
    sa.Column('buy_price', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('stock', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('min_stock', sa.Numeric(precision=10, scale=3), nullable=True),
    sa.Column('unit', sa.String(length=20), nullable=True),
    sa.Column('is_weighted', sa.Boolean(), nullable=True),
    sa.Column('is_sellable', sa.Boolean(), nullable=True),
    sa.Column('track_expiry', sa.Boolean(), nullable=True),
    sa.Column('track_batch', sa.Boolean(), nullable=True),
    sa.Column('image', sa.String(length=500), nullable=True),
    sa.Column('expiry_date', sa.DateTime(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], ),
    sa.ForeignKeyConstraint(['default_supplier_id'], ['suppliers.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('barcode')
    )
    _create_index('products', 'idx_products_active_sellable_name', ['is_active', 'is_sellable', 'name'], unique=False)
    _create_index('products', 'idx_products_barcode', ['barcode'], unique=False)
    _create_index('products', 'idx_products_category_active', ['category_id', 'is_active'], unique=False)
    _create_index('products', 'idx_products_default_supplier', ['default_supplier_id'], unique=False)
    _create_index('products', 'idx_products_is_active', ['is_active'], unique=False)
    _create_index('products', 'idx_products_is_sellable', ['is_sellable'], unique=False)

    _create_table('purchases',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('invoice_number', sa.String(length=100), nullable=False),
    sa.Column('purchase_date', sa.DateTime(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('subtotal', sa.Numeric(precision=12, scale=2), nullable=True),
    sa.Column('discount_amount', sa.Numeric(precision=12, scale=2), nullable=True),
    sa.Column('total_amount', sa.Numeric(precision=12, scale=2), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=False),
    sa.Column('confirmed_by', sa.Integer(), nullable=True),
    sa.Column('confirmed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['confirmed_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('purchases', 'idx_purchases_invoice_number', ['invoice_number'], unique=False)
    _create_index('purchases', 'idx_purchases_purchase_date', ['purchase_date'], unique=False)
    _create_index('purchases', 'idx_purchases_status', ['status'], unique=False)
    _create_index('purchases', 'idx_purchases_supplier_id', ['supplier_id'], unique=False)

    _create_table('sessions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('session_token', sa.String(length=100), nullable=True),
    sa.Column('mobile_bootstrap_token', sa.String(length=255), nullable=True),
    sa.Column('mobile_bootstrap_expires_at', sa.DateTime(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('opened_at', sa.DateTime(), nullable=True),
    sa.Column('closed_at', sa.DateTime(), nullable=True),
    sa.Column('last_activity_at', sa.DateTime(), nullable=True),
    sa.Column('invoices_count', sa.Integer(), nullable=True),
    sa.Column('total_sales', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('disconnect_reason', sa.String(length=50), nullable=True),
    sa.Column('is_abnormal', sa.Boolean(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('session_token')
    )
    _create_index('sessions', 'idx_sessions_mobile_bootstrap_token', ['mobile_bootstrap_token'], unique=False)
    _create_index('sessions', 'idx_sessions_token', ['session_token'], unique=False)
    _create_index('sessions', 'idx_sessions_user_id', ['user_id'], unique=False)

    _create_table('stock_counts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('count_type', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('count_date', sa.DateTime(), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=False),
    sa.Column('approved_by', sa.Integer(), nullable=True),
    sa.Column('approved_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['approved_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('stock_counts', 'idx_stock_counts_count_date', ['count_date'], unique=False)
    _create_index('stock_counts', 'idx_stock_counts_status', ['status'], unique=False)

    _create_table('invoice_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('invoice_id', sa.Integer(), nullable=True),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('subtotal', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('invoice_items', 'idx_invoice_items_invoice_id', ['invoice_id'], unique=False)
    _create_index('invoice_items', 'idx_invoice_items_product_id', ['product_id'], unique=False)

    _create_table('invoice_returns',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('original_invoice_id', sa.Integer(), nullable=False),
    sa.Column('cashier_id', sa.Integer(), nullable=False),
    sa.Column('total_refunded', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('refund_method', sa.String(length=20), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['cashier_id'], ['users.id'], ),
    sa.ForeignKeyConstraint(['original_invoice_id'], ['invoices.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('invoice_returns', 'idx_returns_cashier_id', ['cashier_id'], unique=False)
    _create_index('invoice_returns', 'idx_returns_created_at', ['created_at'], unique=False)
    _create_index('invoice_returns', 'idx_returns_invoice_id', ['original_invoice_id'], unique=False)

    _create_table('product_barcodes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('barcode', sa.String(length=100), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('barcode')
    )
    _create_index('product_barcodes', 'idx_product_barcodes_barcode', ['barcode'], unique=False)

    _create_table('purchase_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('purchase_id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('purchase_price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('selling_price', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('line_total', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('expiry_date', sa.DateTime(), nullable=True),
    sa.Column('batch_number', sa.String(length=100), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.ForeignKeyConstraint(['purchase_id'], ['purchases.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('purchase_items', 'idx_purchase_items_product_id', ['product_id'], unique=False)
    _create_index('purchase_items', 'idx_purchase_items_purchase_id', ['purchase_id'], unique=False)

    _create_table('invoice_return_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('return_id', sa.Integer(), nullable=False),
    sa.Column('invoice_item_id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('subtotal', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.ForeignKeyConstraint(['invoice_item_id'], ['invoice_items.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.ForeignKeyConstraint(['return_id'], ['invoice_returns.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('invoice_return_items', 'idx_return_items_invoice_item_id', ['invoice_item_id'], unique=False)
    _create_index('invoice_return_items', 'idx_return_items_product_id', ['product_id'], unique=False)
    _create_index('invoice_return_items', 'idx_return_items_return_id', ['return_id'], unique=False)

    _create_table('product_batches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('purchase_item_id', sa.Integer(), nullable=True),
    sa.Column('supplier_id', sa.Integer(), nullable=True),
    sa.Column('batch_number', sa.String(length=100), nullable=True),
    sa.Column('expiry_date', sa.DateTime(), nullable=True),
    sa.Column('received_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('available_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('purchase_price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('selling_price', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('received_at', sa.DateTime(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.ForeignKeyConstraint(['purchase_item_id'], ['purchase_items.id'], ),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('product_batches', 'idx_product_batches_expiry_date', ['expiry_date'], unique=False)
    _create_index('product_batches', 'idx_product_batches_product_available_expiry', ['product_id', 'available_quantity', 'expiry_date'], unique=False)
    _create_index('product_batches', 'idx_product_batches_product_id', ['product_id'], unique=False)
    _create_index('product_batches', 'idx_product_batches_status', ['status'], unique=False)

    _create_table('invoice_item_batch_allocations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('invoice_item_id', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('returned_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['batch_id'], ['product_batches.id'], ),
    sa.ForeignKeyConstraint(['invoice_item_id'], ['invoice_items.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('invoice_item_batch_allocations', 'idx_invoice_item_batch_allocations_batch_id', ['batch_id'], unique=False)
    _create_index('invoice_item_batch_allocations', 'idx_invoice_item_batch_allocations_item_id', ['invoice_item_id'], unique=False)

    _create_table('stock_count_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('stock_count_id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=True),
    sa.Column('system_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('counted_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('difference_quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('adjustment_reason', sa.Text(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['batch_id'], ['product_batches.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.ForeignKeyConstraint(['stock_count_id'], ['stock_counts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('stock_count_items', 'idx_stock_count_items_product_id', ['product_id'], unique=False)
    _create_index('stock_count_items', 'idx_stock_count_items_stock_count_id', ['stock_count_id'], unique=False)

    _create_table('stock_movements',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=True),
    sa.Column('movement_type', sa.String(length=30), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=10, scale=3), nullable=False),
    sa.Column('unit_cost', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('reference_type', sa.String(length=30), nullable=False),
    sa.Column('reference_id', sa.Integer(), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id'], ['product_batches.id'], ),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    _create_index('stock_movements', 'idx_stock_movements_batch_id', ['batch_id'], unique=False)
    _create_index('stock_movements', 'idx_stock_movements_created_at', ['created_at'], unique=False)
    _create_index('stock_movements', 'idx_stock_movements_product_created', ['product_id', 'created_at'], unique=False)
    _create_index('stock_movements', 'idx_stock_movements_product_id', ['product_id'], unique=False)
    _create_index('stock_movements', 'idx_stock_movements_reference', ['reference_type', 'reference_id'], unique=False)

    _upgrade_legacy_sqlite()
    _flush_indexes()


def downgrade() -> None:
    """Downgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    with op.batch_alter_table('stock_movements', schema=None) as batch_op:
        batch_op.drop_index('idx_stock_movements_reference')
        batch_op.drop_index('idx_stock_movements_product_id')
        batch_op.drop_index('idx_stock_movements_product_created')
        batch_op.drop_index('idx_stock_movements_created_at')
        batch_op.drop_index('idx_stock_movements_batch_id')

    op.drop_table('stock_movements')
    with op.batch_alter_table('stock_count_items', schema=None) as batch_op:
        batch_op.drop_index('idx_stock_count_items_stock_count_id')
        batch_op.drop_index('idx_stock_count_items_product_id')

    op.drop_table('stock_count_items')
    with op.batch_alter_table('invoice_item_batch_allocations', schema=None) as batch_op:
        batch_op.drop_index('idx_invoice_item_batch_allocations_item_id')
        batch_op.drop_index('idx_invoice_item_batch_allocations_batch_id')

    op.drop_table('invoice_item_batch_allocations')
    with op.batch_alter_table('product_batches', schema=None) as batch_op:
        batch_op.drop_index('idx_product_batches_status')
        batch_op.drop_index('idx_product_batches_product_id')
        batch_op.drop_index('idx_product_batches_product_available_expiry')
        batch_op.drop_index('idx_product_batches_expiry_date')

    op.drop_table('product_batches')
    with op.batch_alter_table('invoice_return_items', schema=None) as batch_op:
        batch_op.drop_index('idx_return_items_return_id')
        batch_op.drop_index('idx_return_items_product_id')
        batch_op.drop_index('idx_return_items_invoice_item_id')

    op.drop_table('invoice_return_items')
    with op.batch_alter_table('purchase_items', schema=None) as batch_op:
        batch_op.drop_index('idx_purchase_items_purchase_id')
        batch_op.drop_index('idx_purchase_items_product_id')

    op.drop_table('purchase_items')
    with op.batch_alter_table('product_barcodes', schema=None) as batch_op:
        batch_op.drop_index('idx_product_barcodes_barcode')

    op.drop_table('product_barcodes')
    with op.batch_alter_table('invoice_returns', schema=None) as batch_op:
        batch_op.drop_index('idx_returns_invoice_id')
        batch_op.drop_index('idx_returns_created_at')
        batch_op.drop_index('idx_returns_cashier_id')

    op.drop_table('invoice_returns')
    with op.batch_alter_table('invoice_items', schema=None) as batch_op:
        batch_op.drop_index('idx_invoice_items_product_id')
        batch_op.drop_index('idx_invoice_items_invoice_id')

    op.drop_table('invoice_items')
    with op.batch_alter_table('stock_counts', schema=None) as batch_op:
        batch_op.drop_index('idx_stock_counts_status')
        batch_op.drop_index('idx_stock_counts_count_date')

    op.drop_table('stock_counts')
    with op.batch_alter_table('sessions', schema=None) as batch_op:
        batch_op.drop_index('idx_sessions_user_id')
        batch_op.drop_index('idx_sessions_token')
        batch_op.drop_index('idx_sessions_mobile_bootstrap_token')

    op.drop_table('sessions')
    with op.batch_alter_table('purchases', schema=None) as batch_op:
        batch_op.drop_index('idx_purchases_supplier_id')
        batch_op.drop_index('idx_purchases_status')
        batch_op.drop_index('idx_purchases_purchase_date')
        batch_op.drop_index('idx_purchases_invoice_number')

    op.drop_table('purchases')
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_index('idx_products_is_sellable')
        batch_op.drop_index('idx_products_is_active')
        batch_op.drop_index('idx_products_default_supplier')
        batch_op.drop_index('idx_products_category_active')
        batch_op.drop_index('idx_products_barcode')
        batch_op.drop_index('idx_products_active_sellable_name')

    op.drop_table('products')
    with op.batch_alter_table('invoices', schema=None) as batch_op:
        batch_op.drop_index('idx_invoices_payment_created')
        batch_op.drop_index('idx_invoices_is_paid')
        batch_op.drop_index('idx_invoices_is_cancelled')
        batch_op.drop_index('idx_invoices_created_at')
        batch_op.drop_index('idx_invoices_cashier_id')
        batch_op.drop_index('idx_invoices_cashier_created')
        batch_op.drop_index('idx_invoices_cancelled_created')

    op.drop_table('invoices')
    with op.batch_alter_table('customers', schema=None) as batch_op:
        batch_op.drop_index('idx_customers_telegram_status')
        batch_op.drop_index('idx_customers_phone_number')

    op.drop_table('customers')
    op.drop_table('users')
    op.drop_table('system_settings')
    with op.batch_alter_table('suppliers', schema=None) as batch_op:
        batch_op.drop_index('idx_suppliers_name')
        batch_op.drop_index('idx_suppliers_is_active')

    op.drop_table('suppliers')
    with op.batch_alter_table('store_profiles', schema=None) as batch_op:
        batch_op.drop_index('idx_store_profiles_store_id')

    op.drop_table('store_profiles')
    op.drop_table('categories')
    # ### end Alembic commands ###
