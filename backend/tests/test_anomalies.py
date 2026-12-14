"""اختبارات المرحلة 4: كشف الحركات غير المعتادة ومراجعتها وتبليغ المدير بها."""
import json
from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select

import telegram_alerts
from models import (
    AnomalyAlert,
    AuditLog,
    Invoice,
    InvoiceItem,
    InvoiceReturn,
    Product,
    StockMovement,
    User,
)
from services import anomaly_rules as rules
from services import anomaly_service as service
from services.anomaly_rules import Activity, Event, StockLoss, tail_probability
from services.timezone_service import LOCAL_TIMEZONE, local_business_date

END = date(2026, 6, 30)
CASHIER, OTHER, SUPERVISOR = 1, 2, 3


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def back(days: int) -> date:
    return END - timedelta(days=days)


def store(days=60, invoices=50, sales=5000.0, **extra) -> Activity:
    """كاشيران لكل منهما عدد ثابت من الفواتير يومياً."""
    period = [back(n) for n in range(days)]
    return Activity(
        invoices={CASHIER: dict.fromkeys(period, invoices), OTHER: dict.fromkeys(period, invoices)},
        sales=dict.fromkeys(period, sales), **extra,
    )


def events(count, day=END, user=CASHIER, amount=50.0, **extra) -> list[Event]:
    return [Event(user, day, 1000 * day.toordinal() + n, amount, **extra) for n in range(count)]


def scan_today(activity: Activity, known=()):
    return rules.scan(activity, END, END, known)


# ── القواعد ──────────────────────────────────────────────────────────────────

def test_tail_probability_matches_poisson_when_the_rate_is_certain():
    # معدل معروف بدقة (2 في اليوم) → بواسون: P(X≥5) = 0.0527
    assert tail_probability(5, 2e6, 1e6, 1) == pytest.approx(0.05265, rel=1e-3)
    assert tail_probability(0, 1, 1, 1) == 1.0


def test_normal_days_raise_nothing():
    usual = [event for n in range(60) for event in events(1, back(n))]
    assert scan_today(store(returns=usual, cancellations=usual[::3], discounts=usual[::2])) == []


def test_many_returns_by_one_cashier_are_flagged_with_quick_cash_refunds():
    history = [event for n in range(1, 60, 2) for event in events(1, back(n))]
    today = events(9, self_return_minutes=6.0) + events(1, self_return_minutes=300.0)
    [finding] = scan_today(store(returns=history + today))
    assert (finding.kind, finding.user_id, finding.severity) == (rules.RETURNS, CASHIER, rules.HIGH)
    assert finding.facts["count"] == 10
    assert finding.facts["quick_self_returns"] == 9
    assert finding.facts["expected"] < 1


def test_a_cashier_who_always_handles_returns_is_not_flagged():
    desk = [event for n in range(0, 60) for event in events(10, back(n))]
    assert scan_today(store(returns=desk)) == []


def test_trivial_amounts_are_ignored():
    assert scan_today(store(returns=events(10, amount=1.0))) == []


def test_two_weeks_of_history_are_required():
    assert scan_today(store(days=14, returns=events(10))) == []
    assert len(scan_today(store(days=15, returns=events(10)))) == 1


def test_repeated_abuse_does_not_become_the_new_normal():
    abuse = [event for n in range(0, 12) for event in events(10, back(n))]
    findings = rules.scan(store(returns=abuse), back(11), END)
    assert [finding.day for finding in findings] == [back(n) for n in range(11, -1, -1)]


def test_days_the_manager_called_normal_join_the_baseline():
    busy = [event for n in range(0, 40) for event in events(10, back(n))]
    keys = [f"{rules.RETURNS}:{back(n).isoformat()}:u{CASHIER}:p0" for n in range(1, 40)]
    assert len(scan_today(store(returns=busy), known=keys)) == 1
    assert scan_today(store(returns=busy), known=[]) == []


def test_supervisor_cancelling_across_cashiers_is_flagged_once():
    spread = [
        Event(user, END, n, 60.0, actor_id=SUPERVISOR) for n, user in enumerate([CASHIER, OTHER] * 2)
    ]
    activity = store(cancellations=spread)
    activity.invoices.update({user: dict.fromkeys(activity.sales, 25) for user in (4, 5)})
    activity.__post_init__()
    findings = scan_today(activity)
    assert [(finding.user_id, finding.facts["role"]) for finding in findings] == [(SUPERVISOR, "canceller")]


def test_cancellations_of_one_cashier_are_reported_on_the_seller_only():
    burst = [Event(CASHIER, END, n, 60.0, actor_id=SUPERVISOR) for n in range(5)]
    [finding] = scan_today(store(cancellations=burst))
    assert (finding.user_id, finding.facts["role"], finding.facts["cancelled_by"]) == (CASHIER, "seller", [SUPERVISOR])


def test_large_discounts_stand_out_from_routine_small_ones():
    routine = [event for n in range(0, 60) for event in events(5, back(n), amount=3.0, percent=3.0)]
    large = events(4, amount=40.0, percent=35.0)
    [finding] = scan_today(store(discounts=routine + large))
    assert finding.kind == rules.DISCOUNTS
    assert finding.facts["count"] == 4
    assert finding.facts["average_percent"] == 35.0


def test_stock_loss_is_compared_with_usual_losses():
    usual = [StockLoss(n % 7 + 1, back(n), "adjustment_out", 1, 8.0 + n % 5) for n in range(1, 50)]
    losses = usual + [StockLoss(9, END, "adjustment_out", 12, 800.0, 7), StockLoss(8, END, "adjustment_out", 1, 12.0)]
    [finding] = scan_today(store(losses=losses))
    assert (finding.product_id, finding.severity, finding.facts["recorded_by"]) == (9, rules.HIGH, [7])


def test_full_stocktake_is_one_alert():
    losses = [StockLoss(product, END, "adjustment_out", 5, 300.0) for product in range(1, 21)]
    [finding] = scan_today(store(losses=losses))
    assert finding.facts["products"] == 20
    assert finding.product_id is None


def priced(today: dict[float, float], current: float) -> Activity:
    days = {back(n): {10.0: 20.0} for n in range(1, 30)}
    return store(prices={5: {**days, END: today}}, current_price={5: current})


def test_price_cut_then_restored_is_flagged():
    [finding] = scan_today(priced({5.0: 4.0, 10.0: 30.0}, current=10.0))
    assert (finding.kind, finding.product_id) == (rules.PRICE_DROP, 5)
    assert (finding.facts["price"], finding.facts["usual_price"], finding.facts["amount"]) == (5.0, 10.0, 20.0)


def test_a_lasting_price_cut_is_a_decision_not_an_anomaly():
    assert scan_today(priced({5.0: 40.0}, current=5.0)) == []


def test_sales_drop():
    activity = store()
    activity.store_invoices[END] = 30
    [finding] = scan_today(activity)
    assert (finding.kind, finding.severity, finding.facts["expected"]) == (rules.SALES_DROP, rules.INFO, 100)


def test_demand_spike_counts_customers_not_pieces():
    buyers = {back(n): 5 for n in range(1, 30)}
    pieces = {back(n): {10.0: 5.0} for n in range(1, 30)}
    bulk = store(buyers={5: {**buyers, END: 6}}, prices={5: {**pieces, END: {10.0: 200.0}}}, current_price={5: 10.0})
    assert scan_today(bulk) == []
    crowd = store(buyers={5: {**buyers, END: 40}}, prices={5: {**pieces, END: {10.0: 60.0}}}, current_price={5: 10.0})
    [finding] = scan_today(crowd)
    assert (finding.kind, finding.facts["count"]) == (rules.DEMAND_SPIKE, 40)


# ── المتجر الفعلي: الفحص والـ API والتبليغ ───────────────────────────────────

def at(day: date, hour: int, minute: int = 0) -> datetime:
    """وقت محلي → UTC كما يُخزَّن."""
    return datetime.combine(day, time(hour, minute), tzinfo=LOCAL_TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def refund_store(db):
    """شهر بيع عادي، وأمس أرجع الكاشير 6 من فواتيره نقداً بعد 5 دقائق من كل بيعة."""
    cashier = User(name="بائع <أ>", username="seller", hashed_password="x", role="cashier", is_active=True)
    product = Product(name="حليب", barcode="6281200000017", price=40, buy_price=30, stock=500, is_active=True, is_sellable=True)
    db.add_all([cashier, product])
    await db.flush()
    yesterday = local_business_date() - timedelta(days=1)
    for days_ago in range(30, -1, -1):
        day = yesterday - timedelta(days=days_ago)
        for n in range(10):
            invoice = Invoice(
                cashier_id=cashier.id, total=40, final_total=40, created_at=at(day, 10 + n), business_date=day,
            )
            db.add(invoice)
            await db.flush()
            db.add(InvoiceItem(invoice_id=invoice.id, product_id=product.id, price=40, quantity=1, subtotal=40))
            if days_ago == 0 and n < 6:
                db.add(InvoiceReturn(
                    original_invoice_id=invoice.id, cashier_id=cashier.id, total_refunded=40, refund_method="cash",
                    reason="الزبون غيّر رأيه", created_at=at(day, 10 + n, 5), business_date=day,
                ))
    await db.commit()
    return cashier, product, yesterday


@pytest.fixture
def outbox(monkeypatch):
    """بديل تيليجرام: لا يخرج شيء من الاختبارات."""
    sent: list[str] = []

    async def send_alert(message, *, store_id=None):
        sent.append(message)
        return True

    monkeypatch.setattr(telegram_alerts, "send_alert", send_alert)
    return sent


async def supervisor_token(client, db) -> str:
    from auth import get_password_hash

    db.add(User(
        name="مشرف", username="test_super", hashed_password=get_password_hash("super12345"), role="supervisor", is_active=True,
    ))
    await db.commit()
    response = await client.post("/auth/login", data={"username": "test_super", "password": "super12345"})
    return response.json()["access_token"]


async def test_scan_review_and_audit(client, db, admin_token, refund_store):
    cashier, _, yesterday = refund_store
    assert await service.scan_new_days(db) == 1
    # إعادة الفحص لا تكرر التنبيه
    assert await service.scan_new_days(db) == 0

    body = (await client.get("/anomalies", headers=auth(admin_token))).json()
    assert body["counts"] == {"open": 1, "normal": 0, "confirmed": 0}
    assert body["scanned_through"] == yesterday.isoformat()
    [alert] = body["items"]
    assert (alert["kind"], alert["user_name"], alert["date"]) == ("returns", cashier.name, yesterday.isoformat())
    assert "6 مرتجعات" in alert["summary"]
    assert "6 منها رُدّت نقداً" in alert["summary"]

    proof = (await client.get(f"/anomalies/{alert['id']}/evidence", headers=auth(admin_token))).json()["items"]
    assert len(proof) == 6
    assert proof[0]["amount"] == 40
    assert proof[0]["at"].startswith(f"{yesterday.isoformat()}T10:05")

    reviewed = await client.post(
        f"/anomalies/{alert['id']}/review", json={"status": "confirmed", "note": " تحدثت معه "}, headers=auth(admin_token),
    )
    assert reviewed.status_code == 200, reviewed.text
    assert (reviewed.json()["status"], reviewed.json()["note"]) == ("confirmed", "تحدثت معه")
    assert reviewed.json()["reviewed_by"] == "مدير الاختبار"
    assert (await client.get("/anomalies", headers=auth(admin_token))).json()["items"] == []
    log = (await db.execute(select(AuditLog).where(AuditLog.action == "anomaly.review"))).scalar_one()
    assert json.loads(log.after_json)["status"] == "confirmed"

    reopened = await client.post(f"/anomalies/{alert['id']}/review", json={"status": "open"}, headers=auth(admin_token))
    assert (reopened.json()["reviewed_by"], reopened.json()["reviewed_at"]) == (None, None)


async def test_rescan_keeps_what_the_manager_decided(db, refund_store):
    _, _, yesterday = refund_store
    await service.scan_range(db, yesterday, yesterday)
    alert = (await db.execute(select(AnomalyAlert))).scalar_one()
    alert.status, alert.facts_json = "normal", '{"count": 1}'
    await db.commit()
    assert await service.scan_range(db, yesterday, yesterday) == []
    assert (await db.execute(select(AnomalyAlert))).scalar_one().facts_json == '{"count": 1}'


async def test_only_the_admin_sees_alerts(client, db, cashier_token):
    supervisor = await supervisor_token(client, db)
    for token in (cashier_token, supervisor):
        assert (await client.get("/anomalies", headers=auth(token))).status_code == 403
        assert (await client.get("/anomalies/1/evidence", headers=auth(token))).status_code == 403
        assert (await client.post("/anomalies/1/review", json={"status": "normal"}, headers=auth(token))).status_code == 403
    client.cookies.clear()  # جلسة المشرف محفوظة في الكوكيز
    assert (await client.get("/anomalies")).status_code == 401


async def test_unknown_alert_and_bad_status(client, admin_token):
    assert (await client.get("/anomalies/99/evidence", headers=auth(admin_token))).status_code == 404
    assert (await client.post("/anomalies/99/review", json={"status": "x"}, headers=auth(admin_token))).status_code == 422


async def test_manager_is_notified_once_and_names_are_escaped(db, refund_store, outbox):
    await service.scan_new_days(db)
    assert await service.notify_manager(db) == 1
    assert await service.notify_manager(db) == 0
    [message] = outbox
    assert "بائع &lt;أ&gt;" in message
    assert "6 مرتجعات" in message


async def test_failed_message_is_retried(db, refund_store, outbox, monkeypatch):
    await service.scan_new_days(db)

    async def offline(message, *, store_id=None):
        return False

    working = telegram_alerts.send_alert
    monkeypatch.setattr(telegram_alerts, "send_alert", offline)
    assert await service.notify_manager(db) == 0
    monkeypatch.setattr(telegram_alerts, "send_alert", working)
    assert await service.notify_manager(db) == 1


async def test_old_and_informational_alerts_are_not_sent(db, outbox):
    today = local_business_date()
    facts = json.dumps({"count": 5, "expected": 100, "amount": 10, "quantity": 5})
    db.add_all([
        AnomalyAlert(key="old", kind="returns", business_date=today - timedelta(days=20), severity="high", facts_json=facts),
        AnomalyAlert(key="info", kind="sales_drop", business_date=today - timedelta(days=1), severity="info", facts_json=facts),
    ])
    await db.commit()
    assert await service.notify_manager(db) == 0
    assert outbox == []


async def test_price_evidence_names_who_changed_the_price(client, db, admin_token):
    admin = (await db.execute(select(User))).scalars().first()
    product = Product(name="زيت", barcode="6281200000024", price=10, buy_price=7, stock=50, is_active=True, is_sellable=True)
    db.add(product)
    await db.flush()
    yesterday = local_business_date() - timedelta(days=1)
    db.add_all([
        AuditLog(
            user_id=admin.id, action="product.update", entity_type="product", entity_id=product.id, created_at=at(yesterday, 11),
            before_json='{"price": 10.0}', after_json='{"price": 5.0}',
        ),
        AuditLog(
            user_id=admin.id, action="product.update", entity_type="product", entity_id=product.id, created_at=at(yesterday, 12),
            before_json='{"stock": 1}', after_json='{"stock": 2}',
        ),
    ])
    alert = AnomalyAlert(
        key="price", kind="price_drop", business_date=yesterday, severity="medium", product_id=product.id,
        facts_json=json.dumps({"price": 5, "usual_price": 10, "quantity": 3, "amount": 15}),
    )
    db.add(alert)
    await db.commit()
    [change] = (await client.get(f"/anomalies/{alert.id}/evidence", headers=auth(admin_token))).json()["items"]
    assert change["user_name"] == admin.name
    assert change["note"] == "السعر من 10.0 إلى 5.0"


async def test_upgrade_balancing_movements_are_not_losses(db, refund_store):
    _, product, yesterday = refund_store
    for reason, quantity in ((service._UPGRADE_REASON, 90), ("جرد", 20)):
        db.add(StockMovement(
            product_id=product.id, movement_type="adjustment_out", quantity=quantity, unit_cost=30, reference_type="manual",
            reason=reason, created_at=at(yesterday, 20), business_date=yesterday,
        ))
    await db.commit()
    activity = await service.load_activity(db, yesterday, yesterday)
    assert [(loss.quantity, loss.value) for loss in activity.losses] == [(20, 600)]
