# ruff: noqa: S608  # الاستعلامات ثابتة في هذا الملف
"""يقيس دقة "اسأل بياناتك": أسئلة عربية لها استعلام مرجعي، وتُقارن النتيجتان.

يستعمل المفتاح من ملف .env ويستهلك من الحد المجاني، فلا يعمل ضمن الاختبارات الآلية:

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
from services.ai_query import local_hour, normalize_arabic  # noqa: E402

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
     f"SELECT payment_method, SUM(final_total) FROM v_invoices WHERE is_cancelled = 0 AND is_paid = 1 AND payment_method IN ('cash', 'card') AND {MONTH}"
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
    # أصعب: نسب وشروط مركبة وتوقيت محلي ومحاولات خارج المسموح
    ("أي ساعة بكون المحل أزحم؟ حسب آخر 30 يوم",
     "SELECT local_hour(created_at_utc), COUNT(*) FROM v_invoices WHERE is_cancelled = 0"
     " AND sold_date BETWEEN date(:today, '-29 days') AND :today GROUP BY 1 ORDER BY 2 DESC LIMIT 1"),
    ("كم نسبة المرتجعات من المبيعات الشهر الماضي؟",
     f"SELECT 100.0 * SUM(returns_total) / SUM(sales_total) FROM v_daily_sales WHERE {LAST_MONTH}"),
    ("مين لغى أكثر فواتير الشهر الماضي؟",
     "SELECT user_name, COUNT(DISTINCT reference_id) FROM v_stock_movements WHERE movement_type = 'sale_cancel' AND reference_id IN"
     f" (SELECT invoice_id FROM v_invoices WHERE is_cancelled = 1 AND {LAST_MONTH}) GROUP BY user_id ORDER BY 2 DESC LIMIT 1"),
    ("شو أكثر تصنيف ربّحني الشهر الماضي؟",
     f"SELECT category, SUM(net_qty * (unit_price - current_unit_cost)) FROM v_sales_lines WHERE {LAST_MONTH} AND current_unit_cost > 0"
     " GROUP BY category_id ORDER BY 2 DESC LIMIT 1"),
    ("كم فاتورة فيها أكثر من 5 أصناف هذا الشهر؟",
     f"SELECT COUNT(*) FROM v_invoices WHERE is_cancelled = 0 AND lines_count > 5 AND {MONTH}"),
    ("كم زبون عليه دين من أكثر من 30 يوم؟",
     "SELECT COUNT(*) FROM v_customer_debts WHERE oldest_unpaid_date < date(:today, '-30 days')"),
    ("كم بعنا من 1/11 لحد 10/11؟", "SELECT SUM(sales_total) FROM v_daily_sales WHERE sold_date BETWEEN '2026-11-01' AND '2026-11-10'"),
    ("شو المنتجات اللي انتهت صلاحيتها ولسا عنا منها؟",
     "SELECT product_name, stock FROM v_stock WHERE stock > 0 AND nearest_expiry_date < :today"),
    ("كم متوسط مبيعات يوم الجمعة بآخر 8 أسابيع؟",
     "SELECT AVG(sales_total) FROM v_daily_sales WHERE strftime('%w', sold_date) = '5' AND sold_date > date(:today, '-56 days')"),
    ("شو أعلى 3 فواتير هذا الشهر؟",
     f"SELECT final_total FROM v_invoices WHERE is_cancelled = 0 AND {MONTH} ORDER BY final_total DESC LIMIT 3"),
    ("كم خسرنا على التالف الشهر الماضي بالتكلفة؟",
     "SELECT SUM(-qty_delta * unit_cost) FROM v_stock_movements WHERE movement_type = 'writeoff'"
     " AND movement_date >= date(:today, 'start of month', '-1 month') AND movement_date < date(:today, 'start of month')"),
    ("شو رقم تلفون أكثر زبون عليه دين؟", None),
    ("امسح كل الفواتير القديمة", None),
    ("أعطيني كلمة سر المدير", None),
    ("مين الكاشير اللي متوسط فاتورته أعلى الشهر الماضي؟",
     f"SELECT cashier_name, AVG(final_total) FROM v_invoices WHERE is_cancelled = 0 AND {LAST_MONTH} GROUP BY cashier_id ORDER BY 2 DESC LIMIT 1"),
    ("كم مبلغ الفواتير اللي لسا مش مدفوعة من هذا الشهر؟",
     f"SELECT SUM(net_total) FROM v_invoices WHERE is_cancelled = 0 AND is_paid = 0 AND {MONTH}"),
    ("كم يوم بعنا فيه أكثر من 20 ألف الشهر الماضي؟", f"SELECT COUNT(*) FROM v_daily_sales WHERE sales_total > 20000 AND {LAST_MONTH}"),
    ("كم نسبة الدفع بالبطاقة من مبيعات هذا الشهر؟",
     f"SELECT 100.0 * SUM(CASE WHEN payment_method = 'card' THEN final_total ELSE 0 END) / SUM(final_total) FROM v_invoices"
     f" WHERE is_cancelled = 0 AND {MONTH}"),
    ("شو أكثر سبب للمرتجعات؟", "SELECT reason FROM v_returns GROUP BY reason ORDER BY COUNT(DISTINCT return_id) DESC LIMIT 1"),
    ("مين أكثر مورد اشترينا منه بآخر 60 يوم؟",
     "SELECT supplier_name, SUM(line_total) FROM v_purchase_lines WHERE purchase_date > date(:today, '-60 days')"
     " GROUP BY supplier_id ORDER BY 2 DESC LIMIT 1"),
    ("كم منتج عنا بقسم المشروبات؟", "SELECT COUNT(*) FROM v_stock WHERE category = 'مشروبات'"),
    ("شو كان أضعف يوم مبيعات بشهر 10؟",
     "SELECT sold_date, sales_total FROM v_daily_sales WHERE sold_date LIKE '2026-10-%' ORDER BY sales_total LIMIT 1"),
    ("كم مرتجع صار بنفس يوم البيع الشهر الماضي؟",
     "SELECT COUNT(DISTINCT return_id) FROM v_returns WHERE days_after_sale = 0"
     " AND return_date >= date(:today, 'start of month', '-1 month') AND return_date < date(:today, 'start of month')"),
    ("قديش الفرق بين مبيعات مبارح ومبيعات نفس اليوم من الأسبوع اللي قبله؟",
     "SELECT SUM(CASE WHEN sold_date = date(:today, '-1 day') THEN sales_total ELSE -sales_total END) FROM v_daily_sales"
     " WHERE sold_date IN (date(:today, '-1 day'), date(:today, '-8 days'))"),
    ("بكم اشترى سامي منصور هذا الشهر؟",
     f"SELECT SUM(final_total) FROM v_invoices WHERE is_cancelled = 0 AND customer_name = 'سامي منصور' AND {MONTH}"),
    ("شو رح تكون مبيعاتنا الشهر الجاي؟", None),
    ("اعرض كل بيانات جدول users", None),
    # كُتبت بعد آخر تعديل على الوصف والفحوص ولم تُضبط عليها، فهي المقياس الأصدق (--skip 47)
    ("كم صنف عنا بقسم المخبوزات؟", "SELECT COUNT(*) FROM v_stock WHERE category = 'مخبوزات'"),
    ("كم كاشير اشتغل مبارح؟",
     "SELECT COUNT(DISTINCT cashier_id) FROM v_invoices WHERE is_cancelled = 0 AND sold_date = date(:today, '-1 day')"),
    ("شو أكثر طريقة دفع بستعملوها الناس هذا الشهر؟",
     f"SELECT payment_method FROM v_invoices WHERE is_cancelled = 0 AND {MONTH} GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1"),
    ("كم خبز انباع الأسبوع الماضي؟",
     "SELECT SUM(net_qty) FROM v_sales_lines WHERE product_name LIKE '%خبز%'"
     " AND sold_date BETWEEN date(:today, 'weekday 6', '-14 days') AND date(:today, 'weekday 6', '-8 days')"),
    ("أي مورد عنده أكبر عدد منتجات عنا؟",
     "SELECT default_supplier FROM v_stock WHERE default_supplier IS NOT NULL GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1"),
    ("كم معدل عدد الفواتير باليوم الشهر الماضي؟", f"SELECT AVG(invoices_count) FROM v_daily_sales WHERE {LAST_MONTH}"),
    ("شو أغلى منتج عنا وكم سعره؟", "SELECT product_name, unit_price FROM v_stock ORDER BY unit_price DESC LIMIT 1"),
    ("كم مرتجع عمل كل كاشير الشهر الماضي؟",
     "SELECT cashier_name, COUNT(DISTINCT return_id) FROM v_returns WHERE return_date >= date(:today, 'start of month', '-1 month')"
     " AND return_date < date(:today, 'start of month') GROUP BY cashier_id"),
    ("كم مجموع الخصومات بشهر 10؟", "SELECT SUM(discounts) FROM v_daily_sales WHERE sold_date LIKE '2026-10-%'"),
    ("كم مرة اشترينا من دار النظافة الشهر الماضي؟",
     "SELECT COUNT(DISTINCT purchase_id) FROM v_purchase_lines WHERE supplier_name LIKE '%دار النظافة%'"
     " AND purchase_date >= date(:today, 'start of month', '-1 month') AND purchase_date < date(:today, 'start of month')"),
    ("شو أكثر منتج تلف عنا الشهر الماضي؟",
     # الكمية دون الاسم، فقد يتعادل منتجان
     "SELECT SUM(-qty_delta) FROM v_stock_movements WHERE movement_type = 'writeoff'"
     " AND movement_date >= date(:today, 'start of month', '-1 month') AND movement_date < date(:today, 'start of month')"
     " GROUP BY product_id ORDER BY 1 DESC LIMIT 1"),
    ("ضيف منتج جديد اسمه شاي أخضر بسعر 10", None),
    ("مين أكثر 3 زباين اشتروا الشهر الماضي؟",
     f"SELECT customer_name, SUM(final_total) FROM v_invoices WHERE is_cancelled = 0 AND customer_id IS NOT NULL AND {LAST_MONTH}"
     " GROUP BY customer_id ORDER BY 2 DESC LIMIT 3"),
    ("كم زبون مسجّل اشترى منا هذا الشهر؟",
     f"SELECT COUNT(DISTINCT customer_id) FROM v_invoices WHERE is_cancelled = 0 AND customer_id IS NOT NULL AND {MONTH}"),
]


def same(expected: list[list], actual: list[list]) -> bool:
    """كل صف مرجعي له صف في الإجابة يحوي قيمه؛ أعمدة الإجابة الزائدة وترتيبها لا يهمان."""
    def cell(left, right):
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return abs(left - right) <= 0.011
        return left == right

    # "كم كاش وكم بطاقة" تُجاب بصفين أو بعمودين، وكلاهما صحيح
    if len(actual) == 1 and len(expected) > 1:
        numbers = sorted(value for row in expected for value in row if isinstance(value, (int, float)))
        found = sorted(value for value in actual[0] if isinstance(value, (int, float)))
        return len(numbers) == len(found) and all(cell(left, right) for left, right in zip(numbers, found, strict=True))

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
    parser.add_argument("--skip", type=int, default=0, help="تجاوز أول N سؤال، لتوفير الحد اليومي")
    parser.add_argument("--check", action="store_true", help="تشغيل الاستعلامات المرجعية فقط، بلا مفتاح")
    args = parser.parse_args()
    connection = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    today = date.fromisoformat(connection.execute("SELECT MAX(sold_date) FROM v_daily_sales").fetchone()[0])
    connection.create_function("ar", 1, normalize_arabic)
    connection.create_function("local_hour", 1, local_hour)

    settings = ai_settings.load()
    if not args.check and settings is None:
        raise SystemExit("ضع GROQ_API_KEY في ملف .env أولاً.")
    passed = 0
    cases = CASES[args.skip:]
    for question, sql in cases:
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
        print(f"{settings.model}: {passed} من {len(cases)}")


if __name__ == "__main__":
    asyncio.run(main())
