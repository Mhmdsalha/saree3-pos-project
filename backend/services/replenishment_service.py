"""اقتراح الشراء: يحوّل توقع الطلب إلى "ماذا نطلب، وكم، ومن أي مورد".

السياسة (مراجعة دورية): نطلب كل order_every_days يوم، والبضاعة تصل بعد lead_days.
- يُطلب المنتج إن كان المتاح لا يكفي حتى وصول الطلبية *التالية*، مع مخزون أمان.
- الكمية تكفي دورة إضافية حتى لا نطلب قطعة قطعة، إلا ما له تاريخ انتهاء فيُطلب لدورة واحدة.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import date, timedelta

from fastapi import HTTPException
from sqlalchemy import Float, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from models import Invoice, InvoiceItem, InvoiceReturnItem, Product, Purchase, PurchaseItem, StockMovement, Supplier
from services import forecasting
from services.forecasting import Accuracy, ProductHistory, ProductModel, StoreCalendar
from services.inventory_service import signed_movement_quantity
from services.timezone_service import local_business_date, utc_now

# أيام إضافية قبل نافذة التعلّم ليكون للاختبار على الماضي تاريخ كافٍ
BACKTEST_DAYS = 28
MAX_DAYS_LEFT = 60
# مسودة شراء منسية لا تحجب الاقتراح إلى الأبد
DRAFT_VALID_DAYS = 14


@dataclass(frozen=True)
class DemandData:
    today: date
    calendar: StoreCalendar
    histories: dict[int, ProductHistory]

    @property
    def last_day(self) -> date:
        """اليوم الجاري لم يكتمل، فلا يدخل في التعلّم."""
        return self.today - timedelta(days=1)


def _as_float(column):
    # عشرات آلاف الصفوف: Float بدل Decimal يختصر وقت التحميل، والدقة هنا إحصائية
    return type_coerce(column, Float)


def _total(column):
    return _as_float(func.sum(column))


async def load_demand(db: AsyncSession, product_ids: list[int] | None = None) -> DemandData:
    today = local_business_date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=forecasting.HISTORY_DAYS + BACKTEST_DAYS - 1)

    def only(column):
        return [column.in_(product_ids)] if product_ids is not None else []

    not_cancelled = func.coalesce(Invoice.is_cancelled, False) == False
    in_window = Invoice.business_date.between(start, end)
    open_days = (await db.execute(select(Invoice.business_date).where(not_cancelled, in_window).distinct())).scalars().all()
    calendar = forecasting.build_calendar(open_days, start, end)

    products = (
        await db.execute(
            select(Product.id, Product.category_id, _as_float(Product.stock)).where(Product.is_active == True, Product.is_sellable == True, *only(Product.id))
        )
    ).all()

    sold: dict[int, dict[date, float]] = {}
    sales = await db.execute(
        select(InvoiceItem.product_id, Invoice.business_date, _total(InvoiceItem.quantity))
        .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
        .where(not_cancelled, in_window, *only(InvoiceItem.product_id))
        .group_by(InvoiceItem.product_id, Invoice.business_date)
    )
    for product_id, day, quantity in sales:
        sold.setdefault(product_id, {})[day] = float(quantity or 0)
    # المرتجع يُخصم من يوم البيع: لم يكن طلباً حقيقياً
    returned = await db.execute(
        select(InvoiceItem.product_id, Invoice.business_date, _total(InvoiceReturnItem.quantity))
        .join(InvoiceItem, InvoiceItem.id == InvoiceReturnItem.invoice_item_id)
        .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
        .where(not_cancelled, in_window, *only(InvoiceItem.product_id))
        .group_by(InvoiceItem.product_id, Invoice.business_date)
    )
    for product_id, day, quantity in returned:
        sold.setdefault(product_id, {})[day] = max(0.0, sold.get(product_id, {}).get(day, 0.0) - float(quantity or 0))

    movement_filter = only(StockMovement.product_id)
    # created_at مفهرس مع product_id، فلا حاجة لقراءة الدفتر كله
    first_movement = {
        product_id: local_business_date(created_at)
        for product_id, created_at in await db.execute(
            select(StockMovement.product_id, func.min(StockMovement.created_at))
            .where(*movement_filter).group_by(StockMovement.product_id)
        )
        if created_at
    }
    changes: dict[int, dict[date, float]] = {}
    daily = await db.execute(
        select(StockMovement.product_id, StockMovement.business_date, _total(signed_movement_quantity()))
        .where(StockMovement.business_date >= start, *movement_filter)
        .group_by(StockMovement.product_id, StockMovement.business_date)
    )
    for product_id, day, change in daily:
        changes.setdefault(product_id, {})[day] = float(change or 0)

    histories = {}
    for product_id, category_id, stock in products:
        sales_by_day, moves = sold.get(product_id, {}), changes.get(product_id, {})
        candidates = [day for day in (first_movement.get(product_id), min(sales_by_day, default=None)) if day]
        first_day = min(candidates) if candidates else today
        # مجموع الحركات = المخزون الحالي، فالرصيد عند بداية الفترة هو ما يبقى بعد طرح حركاتها
        opening = float(stock or 0) - sum(moves.values())
        out_days, partial_days = _stockouts(first_day, start, end, opening, moves, sales_by_day)
        histories[product_id] = ProductHistory(product_id, category_id, first_day, sales_by_day, out_days, partial_days)
    return DemandData(today, calendar, histories)


def _stockouts(
    first_day: date, start: date, end: date, balance: float, changes: dict[date, float], sold: dict[date, float],
) -> tuple[frozenset[date], frozenset[date]]:
    """يستنتج أيام النفاد من رصيد آخر كل يوم في دفتر الحركات.

    الرصيد السالب ليس نفاداً: المتجر يبيع على المكشوف أو الدفتر القديم ناقص، وفي الحالتين المبيعات هي الطلب.
    """
    out, partial = set(), set()
    for day in forecasting.days_between(start, end):
        opened_empty = abs(balance) <= 0.0005
        balance += changes.get(day, 0.0)
        closed_empty = abs(balance) <= 0.0005
        if day < first_day or not closed_empty:
            continue
        if opened_empty and sold.get(day, 0.0) <= 0:
            out.add(day)
        else:
            partial.add(day)
    return frozenset(out), frozenset(partial)


async def _on_order(db: AsyncSession) -> dict[int, float]:
    rows = await db.execute(
        select(PurchaseItem.product_id, func.sum(PurchaseItem.quantity))
        .join(Purchase, Purchase.id == PurchaseItem.purchase_id)
        .where(Purchase.status == "draft", Purchase.created_at >= utc_now() - timedelta(days=DRAFT_VALID_DAYS))
        .group_by(PurchaseItem.product_id)
    )
    return {product_id: float(quantity or 0) for product_id, quantity in rows}


async def _last_suppliers(db: AsyncSession) -> dict[int, int]:
    """مورد آخر شراء مؤكد، للمنتجات التي لم يُحدَّد لها مورد افتراضي."""
    latest = (
        select(PurchaseItem.product_id, func.max(PurchaseItem.id).label("item_id"))
        .join(Purchase, Purchase.id == PurchaseItem.purchase_id)
        .where(Purchase.status == "confirmed")
        .group_by(PurchaseItem.product_id)
        .subquery()
    )
    rows = await db.execute(
        select(PurchaseItem.product_id, Purchase.supplier_id)
        .join(latest, latest.c.item_id == PurchaseItem.id)
        .join(Purchase, Purchase.id == PurchaseItem.purchase_id)
    )
    return dict(rows.all())


def days_until_empty(stock: float, model: ProductModel, today: date, name: str) -> int | None:
    """كم يوماً يكفي المخزون الحالي. None = أكثر من شهرين."""
    remaining = stock
    for offset in range(MAX_DAYS_LEFT):
        remaining -= model.daily(today + timedelta(days=offset), name)
        if remaining < -0.0005:
            return offset
    return None


@dataclass(frozen=True)
class Plan:
    needed: bool
    quantity: float
    target: float


def plan_order(
    model: ProductModel, name: str, today: date, *, available: float, min_stock: float, weighted: bool,
    perishable: bool, lead_days: int, order_every_days: int, safety_factor: float = forecasting.DEFAULT_SAFETY_FACTOR,
) -> Plan:
    horizon = lead_days + order_every_days
    threshold = max(model.total(today, horizon, name) + safety_factor * model.spread(horizon), min_stock)
    if available >= threshold:
        return Plan(False, 0.0, threshold)
    target = threshold
    if not perishable:
        target += model.total(today + timedelta(days=horizon), order_every_days, name)
    missing = target - available
    quantity = math.ceil(missing * 2 - 1e-6) / 2 if weighted else float(math.ceil(missing - 1e-6))
    return Plan(quantity > 0, quantity, target)


async def build_replenishment(db: AsyncSession, *, lead_days: int, order_every_days: int) -> dict:
    data = await load_demand(db)
    products = (
        await db.execute(select(Product).where(Product.is_active == True, Product.is_sellable == True))
    ).scalars().all()
    prices = {product.id: float(product.price or 0) for product in products}
    histories = list(data.histories.values())

    def compute() -> tuple[dict[int, ProductModel], Accuracy, float]:
        accuracy = forecasting.backtest(histories, data.calendar, prices, data.last_day)
        return (
            forecasting.fit(histories, data.calendar, data.last_day),
            accuracy,
            forecasting.calibrate_safety(
                histories, data.calendar, data.last_day,
                horizon=lead_days + order_every_days, model_name=accuracy.chosen,
            ),
        )

    # حساب خالص قد يأخذ أجزاء من الثانية لآلاف المنتجات، فلا نوقف الكاشير خلاله
    models, accuracy, safety_factor = await asyncio.to_thread(compute)

    on_order = await _on_order(db)
    last_suppliers = await _last_suppliers(db)
    suppliers = dict((await db.execute(select(Supplier.id, Supplier.name).where(Supplier.is_active == True))).all())

    groups: dict[int | None, list[dict]] = {}
    counts = {"order": 0, "ok": 0, "insufficient_data": 0, "no_demand": 0}
    attention = []
    for product in products:
        model = models.get(product.id)
        if model is None:
            continue
        stock, min_stock = float(product.stock or 0), float(product.min_stock or 0)
        pending = on_order.get(product.id, 0.0)
        base = {
            "product_id": product.id, "name": product.name, "barcode": product.barcode, "unit": product.unit or "قطعة",
            "stock": stock, "min_stock": min_stock, "on_order": pending,
        }
        if not model.sufficient:
            counts["insufficient_data"] += 1
            if stock + pending <= min_stock:
                attention.append({**base, "observed_days": model.observed_days})
            continue
        average = model.total(data.today, 7, accuracy.chosen) / 7
        if average <= 0.001:
            counts["no_demand"] += 1
            continue
        plan = plan_order(
            model, accuracy.chosen, data.today, available=stock + pending, min_stock=min_stock,
            weighted=bool(product.is_weighted), perishable=bool(product.track_expiry),
            lead_days=lead_days, order_every_days=order_every_days, safety_factor=safety_factor,
        )
        if not plan.needed:
            counts["ok"] += 1
            continue
        counts["order"] += 1
        days_left = days_until_empty(stock, model, data.today, accuracy.chosen)
        urgency = "out" if stock <= 0 else "critical" if days_left is not None and days_left <= lead_days else "soon"
        supplier_id = product.default_supplier_id or last_suppliers.get(product.id)
        if supplier_id not in suppliers:
            supplier_id = None
        unit_cost = float(product.buy_price or 0)
        groups.setdefault(supplier_id, []).append({
            **base,
            "daily_demand": round(average, 2),
            "next_7_days": round(average * 7, 1),
            "days_left": days_left,
            "urgency": urgency,
            "suggested_quantity": plan.quantity,
            "unit_cost": unit_cost,
            "cost": round(plan.quantity * unit_cost, 2),
        })

    order = {"out": 0, "critical": 1, "soon": 2}
    result = []
    for supplier_id, items in groups.items():
        items.sort(key=lambda row: (order[row["urgency"]], row["days_left"] or 0, -row["cost"]))
        result.append({
            "supplier_id": supplier_id,
            "supplier_name": suppliers.get(supplier_id),
            "urgent": sum(row["urgency"] != "soon" for row in items),
            "cost": round(sum(row["cost"] for row in items), 2),
            "items": items,
        })
    result.sort(key=lambda group: (group["supplier_id"] is None, -group["urgent"], -group["cost"]))
    return {
        "as_of": data.today.isoformat(),
        "lead_days": lead_days,
        "order_every_days": order_every_days,
        "counts": counts,
        "total_cost": round(sum(group["cost"] for group in result), 2),
        "accuracy": accuracy_to_dict(accuracy),
        "suppliers": result,
        "low_without_data": sorted(attention, key=lambda row: row["stock"]),
    }


def accuracy_to_dict(accuracy: Accuracy) -> dict:
    def percent(value: float | None) -> float | None:
        return None if value is None else round(value * 100, 1)

    return {
        "available": accuracy.available,
        "model": accuracy.chosen,
        "model_error_percent": percent(accuracy.smart_error),
        "baseline_error_percent": percent(accuracy.baseline_error),
        "products": accuracy.products,
        "test_days": accuracy.test_days,
    }


async def product_forecast(db: AsyncSession, product_id: int, *, days: int) -> dict:
    """سجل المنتج مع توقع الأيام القادمة، لعرضهما في رسم واحد."""
    data = await load_demand(db)
    history = data.histories.get(product_id)
    if history is None:
        raise HTTPException(404, "المنتج غير موجود أو غير مخصص للبيع")
    histories = list(data.histories.values())
    prices = dict((await db.execute(select(Product.id, Product.price))).all())
    name, unit = (await db.execute(select(Product.name, Product.unit).where(Product.id == product_id))).one()

    def compute():
        return (
            forecasting.fit(histories, data.calendar, data.last_day)[product_id],
            forecasting.backtest(histories, data.calendar, prices, data.last_day),
        )

    model, accuracy = await asyncio.to_thread(compute)
    past = forecasting.days_between(max(history.first_day, data.last_day - timedelta(days=41)), data.last_day)
    future = [data.today + timedelta(days=offset) for offset in range(days)]
    return {
        "product_id": product_id,
        "name": name,
        "unit": unit or "قطعة",
        "sufficient": model.sufficient,
        "observed_days": model.observed_days,
        "history": [
            {
                "date": day.isoformat(),
                "sold": round(history.sold.get(day, 0.0), 3),
                "stockout": day in history.out_days or day in history.partial_days,
                "closed": data.calendar.ignores(day),
            }
            for day in past
        ],
        "forecast": [
            {"date": day.isoformat(), "expected": round(model.daily(day, accuracy.chosen), 2)} for day in future
        ] if model.sufficient else [],
    }
