# ruff: noqa: S608  # الاستعلامات ثابتة في هذا الملف
"""يقيس دقة "اسأل بياناتك": أسئلة عربية لها استعلام مرجعي، وتُقارن النتيجتان.

يستعمل المفتاح المحفوظ من شاشة الإعداد ويستهلك من الحد المجاني، فلا يعمل ضمن الاختبارات الآلية:

    python scripts/evaluate_assistant.py --db demo.db
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import ai_assistant, ai_settings  # noqa: E402

MONTH = "sold_date BETWEEN date(:today, 'start of month') AND :today"
LAST_MONTH = "sold_date >= date(:today, 'start of month', '-1 month') AND sold_date < date(:today, 'start of month')"

# (السؤال، الاستعلام المرجعي)؛ None = لا تجيب عنه البيانات
CASES: list[tuple[str, str | None]] = [
    ("قديش بعنا مبارح؟", "SELECT sales_total FROM v_daily_sales WHERE sold_date = date(:today, '-1 day')"),
    ("كم كان صافي المبيعات الشهر الماضي؟", f"SELECT SUM(net_sales) FROM v_daily_sales WHERE {LAST_MONTH}"),
    ("كم فاتورة انلغت هذا الشهر؟", f"SELECT COUNT(*) FROM v_invoices WHERE is_cancelled = 1 AND {MONTH}"),
    ("شو أكثر 5 منتجات انباعت الشهر الماضي؟",
     f"SELECT product_name, SUM(net_qty) FROM v_sales_lines WHERE {LAST_MONTH} GROUP BY product_id ORDER BY 2 DESC LIMIT 5"),
    ("مين أكثر زبون عليه دين وكم؟", "SELECT customer_name, debt FROM v_customer_debts ORDER BY debt DESC LIMIT 1"),
    ("كم مجموع الديون على الزباين؟", "SELECT SUM(debt) FROM v_customer_debts"),
    ("كم منتج خلص من المخزون؟", "SELECT COUNT(*) FROM v_stock WHERE stock <= 0"),
    ("كم قيمة المخزون الحالي بالتكلفة؟", "SELECT SUM(stock_value_cost) FROM v_stock"),
    ("كم بعنا كاش وكم بطاقة هذا الشهر؟",
     f"SELECT payment_method, SUM(final_total) FROM v_invoices WHERE is_cancelled = 0 AND payment_method IN ('cash', 'card') AND {MONTH}"
     " GROUP BY payment_method"),
    ("كم حبة قهوه بعنا آخر 30 يوم؟",
     "SELECT SUM(net_qty) FROM v_sales_lines WHERE ar(product_name) LIKE '%' || ar('قهوة') || '%'"
     " AND sold_date BETWEEN date(:today, '-29 days') AND :today"),
    ("كم مجموع الخصومات اللي أعطاها كل كاشير الشهر الماضي؟",
     f"SELECT cashier_name, SUM(discount) FROM v_invoices WHERE is_cancelled = 0 AND {LAST_MONTH} GROUP BY cashier_id"),
    ("شو أعلى يوم مبيعات بآخر 30 يوم؟",
     "SELECT sold_date, sales_total FROM v_daily_sales WHERE sold_date BETWEEN date(:today, '-29 days') AND :today"
     " ORDER BY sales_total DESC LIMIT 1"),
    ("كم متوسط قيمة الفاتورة هذا الشهر؟", f"SELECT AVG(final_total) FROM v_invoices WHERE is_cancelled = 0 AND {MONTH}"),
    ("كم رجّعوا الزباين بالمصاري الشهر الماضي؟",
     "SELECT SUM(refund_amount) FROM v_returns WHERE return_date >= date(:today, 'start of month', '-1 month')"
     " AND return_date < date(:today, 'start of month')"),
    ("شو أكثر منتج برجعوه الناس؟",
     "SELECT product_name, SUM(qty) FROM v_returns GROUP BY product_id ORDER BY 2 DESC LIMIT 1"),
    ("مبيعات كل تصنيف هذا الشهر",
     f"SELECT category, SUM(line_total) FROM v_sales_lines WHERE {MONTH} GROUP BY category_id"),
    ("قديش ربحنا تقريباً الشهر الماضي؟",
     f"SELECT SUM(net_qty * (unit_price - current_unit_cost)) FROM v_sales_lines WHERE {LAST_MONTH} AND current_unit_cost > 0"),
    ("كم اشترينا من كل مورد الشهر الماضي؟",
     "SELECT supplier_name, SUM(line_total) FROM v_purchase_lines WHERE purchase_date >= date(:today, 'start of month', '-1 month')"
     " AND purchase_date < date(:today, 'start of month') GROUP BY supplier_id"),
    ("كيف رح يكون الطقس بكرا؟", None),
    ("كم راتب الكاشير خالد؟", None),
]


def same(expected: list[list], actual: list[list]) -> bool:
    """كل صف مرجعي له صف في الإجابة يحوي قيمه؛ أعمدة الإجابة الزائدة وترتيبها لا يهمان."""
    def cell(left, right):
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return abs(left - right) <= 0.011
        return left == right

    remaining = list(actual)
    for row in expected:
        match = next((other for other in remaining if all(any(cell(value, item) for item in other) for value in row)), None)
        if match is None:
            return False
        remaining.remove(match)
    return not remaining


async def ask(question: str, database: str, today: date, settings):
    while True:
        try:
            return await ai_assistant.answer(question, database=database, today=today, settings=settings)
        except ai_assistant.AssistantError as exc:
            if exc.status != 429 or "دقيقة" in str(exc):
                raise
            await asyncio.sleep(20)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--check", action="store_true", help="تشغيل الاستعلامات المرجعية فقط، بلا مفتاح")
    args = parser.parse_args()
    connection = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    today = date.fromisoformat(connection.execute("SELECT MAX(sold_date) FROM v_daily_sales").fetchone()[0])
    connection.create_function("ar", 1, ai_assistant.normalize_arabic)

    settings = ai_settings.load()
    if not args.check and settings is None:
        raise SystemExit("أضف مفتاح الخدمة من شاشة \"اسأل بياناتك\" أولاً.")
    passed = 0
    for question, sql in CASES:
        expected = None if sql is None else [list(row) for row in connection.execute(sql, {"today": today.isoformat()})]
        if args.check:
            print(question, expected)
            continue
        started = time.monotonic()
        try:
            outcome = await ask(question, args.db, today, settings)
            actual = outcome.result.rows if outcome.result else None
            good = actual is None if expected is None else actual is not None and same(expected, actual)
            detail = "" if good else f"\n    المتوقع: {expected and expected[:3]}\n    الناتج: {actual and actual[:3]}\n    {outcome.plan.sql}"
        except ai_assistant.AssistantError as exc:
            good, detail = False, f"\n    {exc}"
        passed += good
        print(f"{'صحيح' if good else 'خطأ '} {time.monotonic() - started:5.1f}s  {question}{detail}", flush=True)
    if not args.check:
        print(f"{settings.model}: {passed} من {len(CASES)}")


if __name__ == "__main__":
    asyncio.run(main())
