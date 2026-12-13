"""طبقة بيانات الـ AI: الأرقام تطابق الجداول، ولا تسريب لبيانات حساسة."""
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import text

from test_hardening import auth, do_return, live, make_product, sell  # noqa: F401

BACKEND = Path(__file__).resolve().parent.parent
VIEWS = {
    "v_sales_lines", "v_invoices", "v_returns", "v_stock", "v_product_daily_sales", "v_daily_sales",
    "v_customer_debts", "v_stock_movements", "v_purchase_lines",
}


async def query(maker, sql):
    async with maker() as session:
        return [dict(row) for row in (await session.execute(text(sql))).mappings().all()]


async def test_views_reflect_sales_returns_and_cancellations(live):  # noqa: F811
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=20, price=10)

    sold = (await sell(http, token, product, 4, discount=4)).json()           # 36 بعد الخصم
    assert (await do_return(http, token, sold, 1)).status_code == 200         # يُرجع 9
    cancelled = (await sell(http, token, product, 2)).json()
    await http.post(f"/invoices/{cancelled['id']}/cancel", headers=auth(token), json={"reason": "تجربة"})
    debt = await sell(http, token, product, 1, is_paid=False, customer_name="أحمد", customer_phone="059-900 0001")
    assert debt.status_code == 200, debt.text

    lines = await query(maker, "SELECT * FROM v_sales_lines ORDER BY line_id")
    assert [(row["qty"], row["returned_qty"], row["net_qty"]) for row in lines] == [(4, 1, 3), (1, 0, 1)]
    assert lines[1]["customer_id"] is not None

    [day] = await query(maker, "SELECT * FROM v_daily_sales")
    assert (day["invoices_count"], day["cancelled_count"]) == (2, 1)
    assert (day["gross_sales"], day["discounts"], day["sales_total"]) == (50, 4, 46)
    assert (day["returns_total"], day["net_sales"], day["unpaid_total"]) == (9, 37, 10)

    [owed] = await query(maker, "SELECT * FROM v_customer_debts")
    assert (owed["customer_name"], owed["debt"], owed["unpaid_invoices"]) == ("أحمد", 10, 1)
    [returned] = await query(maker, "SELECT * FROM v_returns")
    assert (returned["refund_amount"], returned["days_after_sale"]) == (9, 0)

    moves = await query(maker, "SELECT * FROM v_stock_movements ORDER BY created_at_utc, movement_id")
    assert [m["qty_delta"] for m in moves] == [20, -4, 1, -2, 2, -1]
    assert [m["balance_after"] for m in moves] == [20, 16, 17, 15, 17, 16]
    assert all(m["movement_date"] for m in moves)
    [stock] = await query(maker, "SELECT stock FROM v_stock")
    assert stock["stock"] == 16


async def test_views_never_expose_sensitive_columns(live):  # noqa: F811
    _, maker, _, _ = live
    names = {row["name"] for row in await query(maker, "SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert names == VIEWS
    for view in VIEWS:
        columns = [row["name"] for row in await query(maker, f"PRAGMA table_info({view})")]
        leaked = [c for c in columns if re.search(r"phone|password|token|telegram|username", c)]
        assert columns and not leaked, (view, leaked)


def generate(db: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(BACKEND / "scripts" / "generate_demo_data.py"), "--db", str(db), "--days", "14",
         "--products", "40", "--customers", "10", "--invoices-per-day", "20", "--end-date", "2026-06-30", *extra],
        cwd=BACKEND, capture_output=True, text=True, encoding="utf-8",
    )


def test_demo_generator_is_consistent_and_never_replaces_a_real_database(tmp_path):
    demo = tmp_path / "demo.db"
    result = generate(demo)
    assert result.returncode == 0, result.stdout + result.stderr
    with closing(sqlite3.connect(demo)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM v_daily_sales").fetchone()[0] == 14
    assert generate(demo).returncode != 0
    assert generate(demo, "--force").returncode == 0

    for name in ("supermarket.db", "my_store.db"):
        real = tmp_path / name
        real.write_bytes(b"real data")
        assert generate(real, "--force").returncode != 0
        assert real.read_bytes() == b"real data"


@pytest.mark.parametrize("sql", ["DELETE FROM v_stock", "UPDATE v_invoices SET final_total = 0"])
async def test_views_are_not_writable(live, sql):  # noqa: F811
    _, maker, _, _ = live
    with pytest.raises(Exception, match="cannot modify"):
        await query(maker, sql)
