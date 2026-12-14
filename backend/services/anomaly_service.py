"""يشغّل قواعد كشف الشذوذ على بيانات المتجر، ويحفظ النتائج، ويبلّغ المدير.

الفحص لأيام مكتملة فقط، ويعيد اليومين السابقين لأن فواتير الأجهزة المنقطعة تصل متأخرة.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import Float, func, select, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncSession

import telegram_alerts
from models import AnomalyAlert, AuditLog, Invoice, InvoiceItem, InvoiceReturn, Product, StockMovement, User
from services import anomaly_rules as rules
from services.anomaly_rules import Activity, Event, StockLoss
from services.system_settings_service import get_system_setting_value, upsert_system_setting
from services.timezone_service import LOCAL_TIMEZONE, local_business_date, local_iso, to_local, utc_now

logger = logging.getLogger("flowpos.anomalies")

SCANNED_THROUGH_KEY = "anomaly_scanned_through"
# أول تشغيل يراجع آخر شهر؛ الأقدم منه لا يستطيع المدير التحقق منه غالباً
FIRST_SCAN_DAYS = 30
RESCAN_DAYS = 2
# تنبيه أقدم من هذا يظهر في الصفحة ولا يُرسل: جهاز كان مطفأً أسبوعاً لا يُغرق المدير بالرسائل
NOTIFY_WITHIN_DAYS = 3
SCAN_INTERVAL_SECONDS = 3600
# نترك الإقلاع لفتح الصندوق والبيع أولاً
STARTUP_DELAY_SECONDS = 60
STATUSES = ("open", "normal", "confirmed")
# حركات يضيفها تحديث النظام نفسه عند موازنة الدفتر القديم
_UPGRADE_REASON = "تسوية رصيد (ترقية النظام)"

_scan_lock = asyncio.Lock()


def _number(column):
    return type_coerce(column, Float)


def _utc_start_of(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=LOCAL_TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


async def load_activity(db: AsyncSession, start: date, end: date) -> Activity:
    first = start - timedelta(days=rules.HISTORY_DAYS)
    in_window = Invoice.business_date.between(first, end)
    not_cancelled = func.coalesce(Invoice.is_cancelled, False) == False

    invoices: dict[int, dict[date, int]] = defaultdict(dict)
    for user, day, count in await db.execute(
        select(Invoice.cashier_id, Invoice.business_date, func.count(Invoice.id))
        .where(in_window, Invoice.cashier_id.isnot(None)).group_by(Invoice.cashier_id, Invoice.business_date)
    ):
        invoices[user][day] = count
    sales = {
        day: float(total or 0)
        for day, total in await db.execute(
            select(Invoice.business_date, _number(func.sum(Invoice.final_total)))
            .where(in_window, not_cancelled).group_by(Invoice.business_date)
        )
    }

    discounts = [
        Event(user, day, invoice_id, float(discount), percent=100 * discount / total)
        for user, day, invoice_id, discount, total in await db.execute(
            select(Invoice.cashier_id, Invoice.business_date, Invoice.id, _number(Invoice.discount), _number(Invoice.total))
            .where(in_window, not_cancelled, Invoice.discount > 0, Invoice.total > 0, Invoice.cashier_id.isnot(None))
        )
    ]

    returns = []
    for user, day, invoice_id, amount, method, returned_at, seller, sold_at in await db.execute(
        select(
            InvoiceReturn.cashier_id, InvoiceReturn.business_date, InvoiceReturn.original_invoice_id,
            _number(InvoiceReturn.total_refunded), InvoiceReturn.refund_method, InvoiceReturn.created_at,
            Invoice.cashier_id, Invoice.created_at,
        ).join(Invoice, Invoice.id == InvoiceReturn.original_invoice_id)
        .where(InvoiceReturn.business_date.between(first, end))
    ):
        own_cash = seller == user and method == "cash" and returned_at and sold_at
        minutes = (returned_at - sold_at).total_seconds() / 60 if own_cash else None
        returns.append(Event(user, day, invoice_id, float(amount or 0), self_return_minutes=minutes))

    cancellations = []
    for invoice_id, seller, actor, day, cancelled_at, total in await db.execute(
        select(
            Invoice.id, Invoice.cashier_id, Invoice.cancelled_by, Invoice.business_date, Invoice.cancelled_at,
            _number(Invoice.final_total),
        ).where(
            Invoice.is_cancelled == True, Invoice.cashier_id.isnot(None),
            func.coalesce(Invoice.cancelled_at, Invoice.created_at) >= _utc_start_of(first),
        )
    ):
        # يوم الإلغاء لا يوم البيع: من يلغي فواتير الأسبوع الماضي يفعلها اليوم
        happened = to_local(cancelled_at).date() if cancelled_at else day
        if first <= happened <= end:
            cancellations.append(Event(seller, happened, invoice_id, float(total or 0), actor_id=actor))

    losses = [
        StockLoss(product_id, day, kind, float(quantity), float(quantity) * float(cost or 0), user)
        for product_id, day, kind, quantity, cost, user in await db.execute(
            select(
                StockMovement.product_id, StockMovement.business_date, StockMovement.movement_type,
                _number(StockMovement.quantity), _number(func.coalesce(StockMovement.unit_cost, Product.buy_price)),
                StockMovement.created_by,
            ).join(Product, Product.id == StockMovement.product_id)
            .where(
                StockMovement.movement_type.in_(("adjustment_out", "writeoff")), StockMovement.business_date.between(first, end),
                func.coalesce(StockMovement.reason, "") != _UPGRADE_REASON,
            )
        )
    ]

    prices: dict[int, dict[date, dict[float, float]]] = defaultdict(lambda: defaultdict(dict))
    for product_id, day, price, quantity in await db.execute(
        select(InvoiceItem.product_id, Invoice.business_date, _number(InvoiceItem.price), _number(func.sum(InvoiceItem.quantity)))
        .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
        .where(in_window, not_cancelled, InvoiceItem.product_id.isnot(None))
        .group_by(InvoiceItem.product_id, Invoice.business_date, InvoiceItem.price)
    ):
        prices[product_id][day][float(price)] = float(quantity or 0)
    buyers: dict[int, dict[date, int]] = defaultdict(dict)
    for product_id, day, count in await db.execute(
        select(InvoiceItem.product_id, Invoice.business_date, func.count(func.distinct(InvoiceItem.invoice_id)))
        .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
        .where(in_window, not_cancelled, InvoiceItem.product_id.isnot(None))
        .group_by(InvoiceItem.product_id, Invoice.business_date)
    ):
        buyers[product_id][day] = count
    current = {
        product_id: float(price or 0)
        for product_id, price in await db.execute(select(Product.id, _number(Product.price)))
    }
    return Activity(dict(invoices), sales, returns, cancellations, discounts, losses, prices, current, buyers)


async def scan_range(db: AsyncSession, start: date, end: date) -> list[AnomalyAlert]:
    """يفحص الأيام ويحفظ الجديد دون commit. يُرجع التنبيهات التي أُضيفت الآن فقط."""
    suspicious = (
        await db.execute(
            select(AnomalyAlert.key).where(
                AnomalyAlert.business_date >= start - timedelta(days=rules.HISTORY_DAYS), AnomalyAlert.status != "normal",
            )
        )
    ).scalars().all()
    activity = await load_activity(db, start, end)
    # لا نمسك قاعدة البيانات أثناء الحساب، والحساب خارج حلقة الأحداث: الكاشير لا ينتظر
    await db.commit()
    findings = await asyncio.to_thread(rules.scan, activity, start, end, suspicious)

    existing = {
        alert.key: alert
        for alert in (
            await db.execute(select(AnomalyAlert).where(AnomalyAlert.business_date.between(start, end)))
        ).scalars()
    }
    added = []
    for finding in findings:
        facts = json.dumps(finding.facts, ensure_ascii=False)
        alert = existing.get(finding.key)
        if alert is None:
            alert = AnomalyAlert(
                key=finding.key, kind=finding.kind, business_date=finding.day, severity=finding.severity,
                user_id=finding.user_id, product_id=finding.product_id, facts_json=facts,
            )
            db.add(alert)
            added.append(alert)
        elif alert.status == "open":  # ما راجعه المدير يبقى كما رآه
            alert.facts_json, alert.severity = facts, finding.severity
    await db.flush()
    return added


async def scan_new_days(db: AsyncSession) -> int:
    """يفحص ما لم يُفحص حتى أمس. آمن للتكرار."""
    async with _scan_lock:
        yesterday = local_business_date() - timedelta(days=1)
        first = yesterday - timedelta(days=FIRST_SCAN_DAYS - 1)
        saved = await get_system_setting_value(db, SCANNED_THROUGH_KEY)
        if saved:
            through = date.fromisoformat(saved)
            if through >= yesterday:
                return 0
            first = max(first, through - timedelta(days=RESCAN_DAYS - 1))
        added = await scan_range(db, first, yesterday)
        await upsert_system_setting(
            db, key=SCANNED_THROUGH_KEY, value=yesterday.isoformat(), description="آخر يوم فُحصت حركاته غير المعتادة",
        )
        await db.commit()
        return len(added)


# ── الشرح ────────────────────────────────────────────────────────────────────

KIND_TITLES = {
    rules.RETURNS: "مرتجعات كثيرة",
    rules.CANCELLATIONS: "إلغاء فواتير كثير",
    rules.DISCOUNTS: "خصومات غير معتادة",
    rules.STOCK_LOSS: "نقص مخزون كبير",
    rules.PRICE_DROP: "بيع بأقل من السعر المعتاد",
    rules.SALES_DROP: "هبوط في المبيعات",
    rules.DEMAND_SPIKE: "إقبال غير عادي على منتج",
}


async def currency_label(db: AsyncSession) -> str:
    return (await get_system_setting_value(db, "store_currency") or "").strip().upper() or "ILS"


def _plain(value: float) -> str:
    text = f"{value:,.2f}"
    return text.rstrip("0").rstrip(".")


def _counted(count: int, few: str, many: str) -> str:
    """3 مرتجعات، 15 مرتجعاً."""
    return f"{count} {few if 3 <= count % 100 <= 10 else many}"


def describe(kind: str, facts: dict, currency: str = "") -> str:
    """لماذا ظهر التنبيه، بالأرقام."""
    amount = f"{_plain(facts.get('amount', 0))} {currency}".strip()
    if kind in (rules.RETURNS, rules.CANCELLATIONS, rules.DISCOUNTS):
        counted, label = {
            rules.RETURNS: (_counted(facts["count"], "مرتجعات", "مرتجعاً"), "قيمتها"),
            rules.CANCELLATIONS: (_counted(facts["count"], "فواتير ملغاة", "فاتورة ملغاة"), "قيمتها"),
            rules.DISCOUNTS: (_counted(facts["count"], "فواتير عليها خصم", "فاتورة عليها خصم"), "مجموع الخصم"),
        }[kind]
        usual = "أقل من واحدة" if facts["expected"] < 1 else f"نحو {_plain(round(facts['expected']))}"
        text = f"{counted}، {label} {amount}. المعتاد في يوم مثله {usual}."
        if facts.get("quick_self_returns"):
            text += (
                f" {facts['quick_self_returns']} منها رُدّت نقداً خلال {rules.QUICK_RETURN_MINUTES} دقيقة من البيع،"
                " والبائع نفسه هو من نفّذ الإرجاع."
            )
        if facts.get("average_percent"):
            text += f" متوسط الخصم {_plain(facts['average_percent'])}%."
        return text
    if kind == rules.STOCK_LOSS:
        if facts["movement_type"] == "many":
            return f"نقص كبير في {_counted(facts['products'], 'منتجات', 'منتجاً')} في يوم واحد، كلفته {amount}."
        label = "إتلاف" if facts["movement_type"] == "writeoff" else "نقص في الجرد"
        usual = f" المعتاد للمنتج الواحد {_plain(facts['usual_amount'])}." if facts.get("usual_amount") else ""
        return f"{label}: الكمية {_plain(facts['quantity'])} وكلفتها {amount}.{usual}"
    if kind == rules.PRICE_DROP:
        return (
            f"بيعت الكمية {_plain(facts['quantity'])} بسعر وصل إلى {_plain(facts['price'])} بدل {_plain(facts['usual_price'])}،"
            f" ثم عاد السعر كما كان. الفرق {amount}."
        )
    if kind == rules.SALES_DROP:
        return f"عدد الفواتير {facts['count']}، والمعتاد في نفس اليوم من الأسبوع {_plain(facts['expected'])}."
    return (
        f"ظهر في {_counted(facts['count'], 'فواتير', 'فاتورة')} (الكمية {_plain(facts['quantity'])})،"
        f" والمعتاد {_plain(round(facts['expected'], 1))} في اليوم."
    )


async def evidence(db: AsyncSession, alert: AnomalyAlert) -> list[dict]:
    """الحركات التي بُني عليها التنبيه، ليتحقق المدير منها بنفسه."""
    facts = json.loads(alert.facts_json)
    names = dict((await db.execute(select(User.id, User.name))).tuples().all())
    invoice_ids = facts.get("invoice_ids", [])

    def row(at, user_id, amount=None, invoice_id=None, note=None, product=None, quantity=None) -> dict:
        return {
            "at": local_iso(at), "user_name": names.get(user_id), "invoice_id": invoice_id, "product_name": product,
            "quantity": quantity, "amount": None if amount is None else round(float(amount), 2), "note": note,
        }

    if alert.kind == rules.RETURNS:
        result = await db.execute(
            select(InvoiceReturn).where(
                InvoiceReturn.original_invoice_id.in_(invoice_ids), InvoiceReturn.cashier_id == alert.user_id,
                InvoiceReturn.business_date == alert.business_date,
            ).order_by(InvoiceReturn.created_at)
        )
        return [
            row(item.created_at, item.cashier_id, item.total_refunded, item.original_invoice_id, item.reason)
            for item in result.scalars()
        ]
    if alert.kind in (rules.CANCELLATIONS, rules.DISCOUNTS):
        invoices = (
            await db.execute(select(Invoice).where(Invoice.id.in_(invoice_ids)).order_by(Invoice.created_at))
        ).scalars()
        if alert.kind == rules.CANCELLATIONS:
            return [row(item.cancelled_at, item.cancelled_by, item.final_total, item.id, item.cancel_reason) for item in invoices]
        return [
            row(item.created_at, item.cashier_id, item.discount, item.id, f"{100 * float(item.discount) / float(item.total):.0f}%")
            for item in invoices if item.total
        ]
    if alert.kind == rules.STOCK_LOSS:
        products = facts.get("product_ids") or [alert.product_id]
        result = await db.execute(
            select(StockMovement, Product.name, Product.buy_price).join(Product, Product.id == StockMovement.product_id).where(
                StockMovement.product_id.in_(products), StockMovement.business_date == alert.business_date,
                StockMovement.movement_type.in_(("adjustment_out", "writeoff")),
            ).order_by(StockMovement.created_at)
        )
        return [
            row(
                item.created_at, item.created_by, float(item.quantity) * float(item.unit_cost or buy_price or 0),
                note=item.reason, product=name, quantity=float(item.quantity),
            )
            for item, name, buy_price in result
        ]
    if alert.kind == rules.PRICE_DROP:
        # من غيّر السعر: اليوم نفسه واليومان حوله
        result = await db.execute(
            select(AuditLog).where(
                AuditLog.action == "product.update", AuditLog.entity_id == alert.product_id,
                AuditLog.created_at >= _utc_start_of(alert.business_date - timedelta(days=1)),
                AuditLog.created_at < _utc_start_of(alert.business_date + timedelta(days=2)),
            ).order_by(AuditLog.id)
        )
        changes = []
        for item in result.scalars():
            try:
                before, after = json.loads(item.before_json or "{}"), json.loads(item.after_json or "{}")
            except ValueError:  # سطر طويل قُصّ عند الحفظ
                continue
            if "price" in after:
                changes.append(row(item.created_at, item.user_id, note=f"السعر من {before.get('price')} إلى {after['price']}"))
        return changes
    return []


# ── التبليغ ──────────────────────────────────────────────────────────────────

async def notify_manager(db: AsyncSession) -> int:
    """رسالة تيليجرام واحدة بكل ما لم يُبلَّغ عنه. بلا إنترنت تبقى التنبيهات بانتظار المحاولة القادمة."""
    since = local_business_date() - timedelta(days=NOTIFY_WITHIN_DAYS)
    rows = (
        await db.execute(
            select(AnomalyAlert, User.name, Product.name)
            .outerjoin(User, User.id == AnomalyAlert.user_id).outerjoin(Product, Product.id == AnomalyAlert.product_id)
            .where(
                AnomalyAlert.status == "open", AnomalyAlert.notified_at.is_(None), AnomalyAlert.business_date >= since,
                AnomalyAlert.severity != rules.INFO,
            ).order_by(AnomalyAlert.business_date, AnomalyAlert.severity, AnomalyAlert.id)
        )
    ).all()
    if not rows:
        return 0
    currency = await currency_label(db)
    # لا نبقي المعاملة مفتوحة بانتظار الإنترنت
    await db.commit()
    lines = ["🔎 <b>حركات تحتاج مراجعتك</b>"]
    for alert, user_name, product_name in rows[:10]:
        subject = user_name or product_name
        title = KIND_TITLES[alert.kind] + (f" - {html.escape(subject)}" if subject else "")
        lines.append(
            f"\n{'🔴' if alert.severity == rules.HIGH else '🟠'} <b>{title}</b> ({alert.business_date.isoformat()})\n"
            + html.escape(describe(alert.kind, json.loads(alert.facts_json), currency))
        )
    if len(rows) > 10:
        lines.append(f"\nوعدد التنبيهات الأخرى {len(rows) - 10}.")
    lines.append("\nقد يكون لها سبب عادي. التفاصيل في صفحة «حركات للمراجعة».")
    if not await telegram_alerts.send_alert("\n".join(lines)):
        return 0
    await db.execute(
        update(AnomalyAlert).where(AnomalyAlert.id.in_([alert.id for alert, _, _ in rows])).values(notified_at=utc_now())
    )
    await db.commit()
    return len(rows)


async def run_forever(session_factory) -> None:
    """مهمة الخلفية: تفحص بعد الإقلاع ثم كل ساعة إن اكتمل يوم جديد. خطأ فيها لا يوقف البيع ولا يوقفها."""
    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    while True:
        try:
            async with session_factory() as db:
                added = await scan_new_days(db)
                sent = await notify_manager(db)
            if added or sent:
                logger.info("anomaly scan: %s new alerts, %s sent", added, sent)
        except Exception:
            logger.exception("anomaly scan failed")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
