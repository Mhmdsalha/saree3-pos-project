"""اختبارات المرحلة 3: التنبؤ بالطلب واقتراح الشراء."""
import random
from datetime import date, timedelta

import pytest

from models import Invoice, InvoiceItem, Product, StockMovement, Supplier, User
from services import forecasting as fc
from services.forecasting import MODEL_BASELINE, MODEL_SMART, ProductHistory, StoreCalendar
from services.replenishment_service import _stockouts, days_until_empty, plan_order
from services.timezone_service import local_business_date, utc_now

END = date(2026, 6, 30)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def history(product_id=1, days=90, demand=lambda day: 10.0, **extra) -> ProductHistory:
    first = END - timedelta(days=days - 1)
    sold = {day: demand(day) for day in fc.days_between(first, END)}
    return ProductHistory(product_id, extra.pop("category_id", 1), first, sold, **extra)


def fit_one(item: ProductHistory, calendar=StoreCalendar()):
    return fc.fit([item], calendar, END)[item.product_id]


# ── المحرّك ──────────────────────────────────────────────────────────────────

def test_steady_demand_is_predicted_exactly():
    model = fit_one(history())
    assert model.total(END + timedelta(days=1), 7) == pytest.approx(70)


def test_weekday_pattern_is_learned():
    model = fit_one(history(demand=lambda day: 40.0 if day.weekday() == 4 else 10.0))
    friday = next(END + timedelta(days=n) for n in range(1, 8) if (END + timedelta(days=n)).weekday() == 4)
    assert model.daily(friday) > 3 * model.daily(friday + timedelta(days=1))


def test_stockout_days_are_not_zero_demand():
    out = frozenset(END - timedelta(days=n) for n in range(0, 10))
    item = history(demand=lambda day: 0.0 if day in out else 10.0)
    ignored = fit_one(item).total(END + timedelta(days=1), 7)
    aware = fit_one(ProductHistory(1, 1, item.first_day, item.sold, out_days=out)).total(END + timedelta(days=1), 7)
    assert ignored < 60
    assert aware == pytest.approx(70)


def test_day_the_product_ran_out_is_a_lower_bound():
    partial = frozenset(END - timedelta(days=n) for n in (0, 1, 2))
    item = history(demand=lambda day: 2.0 if day in partial else 10.0)
    model = fit_one(ProductHistory(1, 1, item.first_day, item.sold, partial_days=partial))
    assert model.total(END + timedelta(days=1), 7) == pytest.approx(70)


def test_one_bulk_purchase_does_not_inflate_the_forecast():
    spike = END - timedelta(days=3)
    model = fit_one(history(demand=lambda day: 1000.0 if day == spike else 10.0))
    assert model.total(END + timedelta(days=1), 7) < 200


def test_new_product_is_reported_as_insufficient():
    assert not fit_one(history(days=13)).sufficient
    assert fit_one(history(days=14)).sufficient


def test_weekly_closing_day_gets_no_demand_but_a_holiday_is_ignored():
    start, holiday = END - timedelta(days=89), END - timedelta(days=2)
    opened = [day for day in fc.days_between(start, END) if day.weekday() != 5 and day != holiday]
    calendar = fc.build_calendar(opened, start, END)
    assert calendar.closed_weekdays == {5}
    assert holiday in calendar.closed_days
    model = fit_one(history(demand=lambda day: 0.0 if day not in opened else 10.0), calendar)
    assert model.total(END + timedelta(days=1), 7) == pytest.approx(60, rel=0.02)


def test_days_before_the_store_started_selling_are_not_zero_demand():
    start = END - timedelta(days=89)
    assert fc.build_calendar([], start, END).closed_days == frozenset(fc.days_between(start, END))
    opened = fc.days_between(END - timedelta(days=19), END)
    calendar = fc.build_calendar(opened, start, END)
    assert calendar.closed_weekdays == frozenset()
    model = fit_one(history(demand=lambda day: 10.0 if day in opened else 0.0), calendar)
    assert model.observed_days == 20
    assert model.total(END + timedelta(days=1), 7) == pytest.approx(70)


def _noisy_store(products=40, seed=5) -> list[ProductHistory]:
    rng = random.Random(seed)
    index = [0.8, 0.8, 0.9, 1.2, 1.7, 1.0, 0.6]
    items = []
    for product_id in range(products):
        mean = rng.uniform(2, 20)
        items.append(history(product_id, demand=lambda day, m=mean: float(max(0, round(rng.gauss(m * index[day.weekday()], m**0.5))))))
    return items


def test_backtest_beats_the_baseline_on_a_noisy_store():
    items = _noisy_store()
    result = fc.backtest(items, StoreCalendar(), {item.product_id: 5.0 for item in items}, END)
    assert result.chosen == MODEL_SMART
    assert result.smart_error < result.baseline_error


def test_baseline_is_used_when_the_model_does_not_beat_it():
    # طلب ثابت تماماً: الاثنان بلا خطأ، فلا مبرر لاعتماد الأعقد
    result = fc.backtest([history()], StoreCalendar(), {1: 1.0}, END)
    assert result.chosen == MODEL_BASELINE


def test_backtest_never_reads_the_days_it_is_judged_on():
    items = _noisy_store(products=5)
    cutoff = END - timedelta(days=7)
    changed = [
        ProductHistory(i.product_id, i.category_id, i.first_day, {d: (v if d <= cutoff else 999.0) for d, v in i.sold.items()})
        for i in items
    ]
    before, after = (fc.fit(rows, StoreCalendar(), cutoff) for rows in (items, changed))
    assert before == after


def test_safety_factor_covers_the_promised_share_of_cases():
    items = _noisy_store(products=120)
    horizon, cutoff = 9, END - timedelta(days=9)
    factor = fc.calibrate_safety(items, StoreCalendar(), cutoff, horizon=horizon, model_name=MODEL_SMART)
    models = fc.fit(items, StoreCalendar(), cutoff)
    start = cutoff + timedelta(days=1)
    covered = sum(
        sum(item.sold[start + timedelta(days=n)] for n in range(horizon))
        <= models[item.product_id].total(start, horizon) + factor * models[item.product_id].spread(horizon)
        for item in items
    )
    assert covered / len(items) >= 0.9


# ── النفاد والكميات ──────────────────────────────────────────────────────────

def test_stockouts_are_read_from_the_ledger():
    day = [END - timedelta(days=n) for n in range(4, -1, -1)]
    changes = {day[0]: 5.0, day[1]: -5.0, day[3]: 8.0}
    out, partial = _stockouts(day[0], day[0], END, 0.0, changes, {day[1]: 5.0})
    assert partial == {day[1]}
    assert out == {day[2]}


def test_selling_below_zero_is_not_a_stockout():
    out, partial = _stockouts(END, END, END, -3.0, {END: -2.0}, {END: 2.0})
    assert not out and not partial


def _plan(model, **overrides):
    defaults = {
        "available": 0.0, "min_stock": 0.0, "weighted": False, "perishable": False, "lead_days": 2, "order_every_days": 7,
    }
    return plan_order(model, MODEL_SMART, END + timedelta(days=1), **{**defaults, **overrides})


def test_order_quantity_covers_until_the_next_delivery():
    model = fit_one(history())
    assert _plan(model).quantity >= 160  # 9 أيام + دورة 7 أيام
    assert 90 <= _plan(model, perishable=True).quantity < _plan(model).quantity
    assert not _plan(model, available=500).needed
    assert _plan(model, available=200, min_stock=300).needed


def test_weighted_products_are_ordered_in_half_units():
    quantity = _plan(fit_one(history(demand=lambda day: 1.3)), weighted=True).quantity
    assert quantity * 2 == int(quantity * 2)


def test_days_left():
    model = fit_one(history())
    today = END + timedelta(days=1)
    assert days_until_empty(0, model, today, MODEL_SMART) == 0
    assert days_until_empty(25, model, today, MODEL_SMART) == 2
    assert days_until_empty(10_000, model, today, MODEL_SMART) is None


# ── الـ API ──────────────────────────────────────────────────────────────────

async def _seed_store(db, *, days=40, **product_fields):
    """متجر يبيع 5 قطع يومياً من منتج واحد، وبقي منه 3."""
    supplier = Supplier(name="مورد", is_active=True)
    cashier = User(name="بائع", username="seller", hashed_password="x", role="cashier", is_active=True)
    db.add_all([supplier, cashier])
    await db.flush()
    product = Product(
        name="حليب", barcode="6281200000017", price=6, buy_price=4, stock=3, min_stock=2, is_active=True, is_sellable=True,
        default_supplier_id=supplier.id, **product_fields,
    )
    db.add(product)
    await db.flush()
    today = local_business_date()
    opened_at = utc_now() - timedelta(days=days)
    db.add(StockMovement(
        product_id=product.id, movement_type="opening_balance", quantity=days * 5 + 3, reference_type="manual",
        created_at=opened_at, business_date=today - timedelta(days=days),
    ))
    for back in range(days, 0, -1):
        sold_at = utc_now() - timedelta(days=back)
        invoice = Invoice(
            cashier_id=cashier.id, total=30, final_total=30, created_at=sold_at,
            business_date=today - timedelta(days=back),
        )
        db.add(invoice)
        await db.flush()
        db.add(InvoiceItem(invoice_id=invoice.id, product_id=product.id, price=6, quantity=5, subtotal=30))
        db.add(StockMovement(
            product_id=product.id, movement_type="sale", quantity=5, reference_type="invoice", reference_id=invoice.id,
            created_at=sold_at, business_date=today - timedelta(days=back),
        ))
    await db.commit()
    return supplier, product


async def test_replenishment_suggests_the_product_and_a_draft_reduces_it(client, db, admin_token):
    supplier, product = await _seed_store(db, track_expiry=True)
    headers = auth(admin_token)
    report = (await client.get("/forecast/replenishment", headers=headers)).json()
    group = report["suppliers"][0]
    item = group["items"][0]
    assert (group["supplier_id"], item["product_id"]) == (supplier.id, product.id)
    assert item["daily_demand"] == pytest.approx(5, abs=0.1)
    assert item["urgency"] == "critical"
    assert item["suggested_quantity"] >= 42  # 9 أيام × 5 − 3

    # الصلاحية غير معروفة قبل وصول البضاعة: المسودة تُحفظ بدونها
    draft = await client.post("/purchases", headers=headers, json={
        "supplier_id": supplier.id, "invoice_number": "طلبية", "purchase_date": "2026-03-26T10:00:00Z",
        "items": [{"product_id": product.id, "quantity": item["suggested_quantity"], "purchase_price": item["unit_cost"]}],
    })
    assert draft.status_code == 200, draft.text
    await db.refresh(product)
    assert float(product.stock) == 3  # لا شيء يدخل المخزون قبل التأكيد

    after = (await client.get("/forecast/replenishment", headers=headers)).json()
    assert after["counts"]["order"] == 0


async def test_draft_is_confirmed_only_after_the_expiry_is_entered(client, db, admin_token):
    supplier, product = await _seed_store(db, days=1, track_expiry=True)
    headers = auth(admin_token)
    line = {"product_id": product.id, "quantity": 10, "purchase_price": 4}
    draft = (await client.post("/purchases", headers=headers, json={
        "supplier_id": supplier.id, "invoice_number": "طلبية", "purchase_date": "2026-03-26T10:00:00Z", "items": [line],
    })).json()
    rejected = await client.post(f"/purchases/{draft['id']}/confirm", headers=headers)
    assert rejected.status_code == 422
    assert (await client.get(f"/purchases/{draft['id']}", headers=headers)).json()["status"] == "draft"

    # 22:00 UTC = منتصف ليل اليوم التالي في المتجر؛ يجب أن يعود التاريخ نفسه لا اليوم السابق
    updated = await client.put(f"/purchases/{draft['id']}", headers=headers, json={
        "items": [{**line, "expiry_date": "2027-01-14T22:00:00Z"}],
    })
    assert updated.json()["items"][0]["expiry_date"].startswith("2027-01-15T00:00:00+")
    assert (await client.post(f"/purchases/{draft['id']}/confirm", headers=headers)).status_code == 200
    await db.refresh(product)
    assert float(product.stock) == 13


async def test_new_store_gets_no_misleading_number(client, db, admin_token):
    _, product = await _seed_store(db, days=5)
    product.stock = 1
    await db.commit()
    report = (await client.get("/forecast/replenishment", headers=auth(admin_token))).json()
    assert report["suppliers"] == []
    assert report["counts"]["insufficient_data"] == 1
    assert report["accuracy"]["available"] is False
    assert [row["product_id"] for row in report["low_without_data"]] == [product.id]
    chart = (await client.get(f"/forecast/products/{product.id}", headers=auth(admin_token))).json()
    assert chart["sufficient"] is False and chart["forecast"] == []


async def test_old_products_without_any_sale_are_unknown_not_enough_stock(client, db, admin_token):
    """منتج مسجل منذ شهرين ولم يُبع عبر النظام شيء: لا نعرف طلبه، ولا نقول إن مخزونه يكفي."""
    product = Product(name="أرز", barcode="6281200000024", price=5, stock=0, min_stock=3, is_active=True, is_sellable=True)
    db.add(product)
    await db.flush()
    long_ago = utc_now() - timedelta(days=60)
    for kind in ("opening_balance", "adjustment_out"):
        db.add(StockMovement(product_id=product.id, movement_type=kind, quantity=4, reference_type="manual", created_at=long_ago,
                             business_date=local_business_date(long_ago)))
    await db.commit()
    report = (await client.get("/forecast/replenishment", headers=auth(admin_token))).json()
    assert report["counts"] == {"order": 0, "ok": 0, "insufficient_data": 1, "no_demand": 0}
    assert [row["product_id"] for row in report["low_without_data"]] == [product.id]


async def test_empty_store_does_not_fail(client, admin_token):
    report = await client.get("/forecast/replenishment", headers=auth(admin_token))
    assert report.status_code == 200
    assert report.json()["suppliers"] == []


async def test_product_forecast_returns_history_and_future(client, db, admin_token):
    _, product = await _seed_store(db)
    chart = (await client.get(f"/forecast/products/{product.id}?days=7", headers=auth(admin_token))).json()
    assert len(chart["forecast"]) == 7
    assert chart["history"][-1]["sold"] == 5
    assert chart["forecast"][0]["date"] == local_business_date().isoformat()
    assert (await client.get("/forecast/products/99999", headers=auth(admin_token))).status_code == 404


async def test_cashiers_cannot_see_purchasing_data(client, cashier_token):
    for path in ("/forecast/replenishment", "/forecast/products/1"):
        assert (await client.get(path, headers=auth(cashier_token))).status_code == 403
