"""أسئلة شائعة باستعلامات مكتوبة سلفاً: تعمل بلا إنترنت وبلا مفتاح، ولا تستهلك من الحد المجاني."""
from __future__ import annotations

from services.ai_plan import Column, Plan


def _plan(sql: str, answer: str, explanation: str, **columns: tuple[str, str]) -> Plan:
    return Plan(sql.strip(), answer, explanation, tuple(Column(name, label, kind) for name, (label, kind) in columns.items()))


READY_QUESTIONS: dict[str, Plan] = {
    "كم بعت اليوم؟": _plan(
        """
SELECT COALESCE(SUM(sales_total), 0) AS sales, COALESCE(SUM(invoices_count), 0) AS invoice_count,
       COALESCE(SUM(returns_total), 0) AS returned, COALESCE(SUM(net_sales), 0) AS net
FROM v_daily_sales WHERE sold_date = :today
""",
        "مبيعات اليوم {sales} من {invoice_count} فاتورة، والصافي بعد المرتجعات {net}.",
        "مجموع فواتير اليوم بعد الخصم، دون الملغاة. المرتجعات محسوبة على يوم الإرجاع.",
        sales=("المبيعات", "money"), invoice_count=("الفواتير", "count"), returned=("المرتجعات", "money"), net=("الصافي", "money"),
    ),
    "كم مبيعات هذا الشهر مقارنة بنفس الأيام من الشهر الماضي؟": _plan(
        """
WITH totals AS (
  SELECT COALESCE(SUM(CASE WHEN sold_date >= date(:today, 'start of month') THEN net_sales END), 0) AS this_month,
         COALESCE(SUM(CASE WHEN sold_date < date(:today, 'start of month') THEN net_sales END), 0) AS last_month
  FROM v_daily_sales
  WHERE sold_date BETWEEN date(:today, 'start of month') AND :today
     OR sold_date BETWEEN date(:today, 'start of month', '-1 month')
        AND MIN(date(:today, 'start of month', '-1 month', '+' || (strftime('%d', :today) - 1) || ' days'),
                date(:today, 'start of month', '-1 day'))
)
SELECT this_month, last_month, ROUND(100.0 * (this_month - last_month) / NULLIF(last_month, 0), 1) AS change_pct FROM totals
""",
        "صافي مبيعات هذا الشهر حتى اليوم {this_month}، مقابل {last_month} لنفس الأيام من الشهر الماضي.",
        "الصافي بعد الخصم والمرتجعات، من أول الشهر حتى مثل هذا اليوم في الشهرين.",
        this_month=("هذا الشهر", "money"), last_month=("الشهر الماضي", "money"), change_pct=("نسبة التغيّر", "percent"),
    ),
    "ما أكثر 10 منتجات مبيعاً هذا الشهر؟": _plan(
        """
SELECT product_name, ROUND(SUM(net_qty), 2) AS qty, ROUND(SUM(line_total), 2) AS revenue
FROM v_sales_lines WHERE sold_date BETWEEN date(:today, 'start of month') AND :today
GROUP BY product_id, product_name ORDER BY qty DESC, revenue DESC LIMIT 10
""",
        "الأكثر مبيعاً هذا الشهر: {product_name}، بكمية {qty}.",
        "الكمية بعد طرح المرتجع، من أول الشهر حتى اليوم. القيمة قبل خصم الفاتورة.",
        product_name=("المنتج", "text"), qty=("الكمية", "quantity"), revenue=("قيمة المبيعات", "money"),
    ),
    "ما أكثر 10 منتجات ربحاً آخر 30 يوم؟": _plan(
        """
SELECT product_name, ROUND(SUM(net_qty * (unit_price - current_unit_cost)), 2) AS profit, ROUND(SUM(net_qty), 2) AS qty
FROM v_sales_lines WHERE sold_date BETWEEN date(:today, '-29 days') AND :today AND current_unit_cost > 0
GROUP BY product_id, product_name ORDER BY profit DESC LIMIT 10
""",
        "الأعلى ربحاً آخر 30 يوم: {product_name}، بربح تقديري {profit}.",
        "الربح تقديري: سعر البيع ناقص تكلفة المنتج الحالية، قبل خصم الفاتورة. المنتجات بلا تكلفة مسجلة غير محسوبة.",
        product_name=("المنتج", "text"), profit=("الربح التقديري", "money"), qty=("الكمية", "quantity"),
    ),
    "ما المنتجات التي أوشكت على النفاد؟": _plan(
        """
SELECT product_name, stock, min_stock, default_supplier FROM v_stock
WHERE stock_status IN ('out', 'low') ORDER BY stock_status = 'low', stock, product_name LIMIT 200
""",
        "",
        "المنتجات الفعّالة التي نفدت أو وصل مخزونها إلى الحد الأدنى. النافدة أولاً.",
        product_name=("المنتج", "text"), stock=("المخزون", "quantity"), min_stock=("الحد الأدنى", "quantity"),
        default_supplier=("المورد", "text"),
    ),
    "ما المنتجات التي لم تُبع منذ 30 يوم؟": _plan(
        """
SELECT product_name, stock, stock_value_cost FROM v_stock
WHERE stock > 0 AND product_id NOT IN (
  SELECT product_id FROM v_product_daily_sales WHERE sold_date >= date(:today, '-29 days') AND product_id IS NOT NULL)
ORDER BY stock_value_cost DESC LIMIT 200
""",
        "",
        "منتجات لها مخزون ولم تُبع في آخر 30 يوم، والأعلى قيمة أولاً.",
        product_name=("المنتج", "text"), stock=("المخزون", "quantity"), stock_value_cost=("قيمته بالتكلفة", "money"),
    ),
    "ما المنتجات التي تنتهي صلاحيتها خلال 30 يوم؟": _plan(
        """
SELECT product_name, nearest_expiry_date, stock FROM v_stock
WHERE stock > 0 AND nearest_expiry_date <= date(:today, '+30 days') ORDER BY nearest_expiry_date, product_name LIMIT 200
""",
        "الأقرب انتهاءً: {product_name} بتاريخ {nearest_expiry_date}.",
        "حسب أقرب تاريخ انتهاء لكل منتج له مخزون، ويشمل المنتهي فعلاً.",
        product_name=("المنتج", "text"), nearest_expiry_date=("تاريخ الانتهاء", "date"), stock=("المخزون", "quantity"),
    ),
    "من العملاء الذين عليهم ديون؟": _plan(
        """
SELECT customer_name, ROUND(debt, 2) AS debt, unpaid_invoices, oldest_unpaid_date
FROM v_customer_debts WHERE debt > 0 ORDER BY debt DESC LIMIT 200
""",
        "أعلى دين على {customer_name}: {debt}.",
        "مجموع الفواتير الآجلة غير المدفوعة لكل عميل.",
        customer_name=("العميل", "text"), debt=("الدين", "money"), unpaid_invoices=("فواتير غير مدفوعة", "count"),
        oldest_unpaid_date=("أقدم فاتورة", "date"),
    ),
    "كم مبيعات كل كاشير هذا الشهر؟": _plan(
        """
SELECT cashier_name, COUNT(*) AS invoice_count, ROUND(SUM(final_total), 2) AS sales, ROUND(AVG(final_total), 2) AS average
FROM v_invoices WHERE is_cancelled = 0 AND sold_date BETWEEN date(:today, 'start of month') AND :today
GROUP BY cashier_id, cashier_name ORDER BY sales DESC LIMIT 100
""",
        "أعلى مبيعات هذا الشهر: {cashier_name} بمبلغ {sales}.",
        "مجموع الفواتير بعد الخصم وقبل المرتجعات، دون الملغاة.",
        cashier_name=("الكاشير", "text"), invoice_count=("الفواتير", "count"), sales=("المبيعات", "money"),
        average=("متوسط الفاتورة", "money"),
    ),
    "ما أفضل أيام الأسبوع مبيعاً؟": _plan(
        """
SELECT CASE CAST(strftime('%w', sold_date) AS INTEGER) WHEN 0 THEN 'الأحد' WHEN 1 THEN 'الاثنين' WHEN 2 THEN 'الثلاثاء'
         WHEN 3 THEN 'الأربعاء' WHEN 4 THEN 'الخميس' WHEN 5 THEN 'الجمعة' ELSE 'السبت' END AS day_name,
       ROUND(AVG(net_sales), 2) AS average, COUNT(*) AS days
FROM v_daily_sales WHERE sold_date >= date(:today, '-84 days') AND sold_date < :today
GROUP BY strftime('%w', sold_date) ORDER BY average DESC LIMIT 7
""",
        "أفضل يوم هو {day_name}، بمتوسط {average}.",
        "متوسط صافي المبيعات اليومي في آخر 12 أسبوعاً، دون اليوم الحالي. الأيام بلا أي حركة غير محسوبة.",
        day_name=("اليوم", "text"), average=("متوسط المبيعات", "money"), days=("عدد الأيام", "count"),
    ),
}
