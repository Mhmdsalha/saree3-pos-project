"""اختبارات الأمان وسلامة البيانات (المراحل 0-2): كل اختبار يمثّل ثغرة أو خللاً كان موجوداً."""
import asyncio
import os
import sqlite3
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from models import AuditLog, Invoice, Product, ProductBatch, StockMovement, Supplier, User
from services.inventory_service import ledger_mismatches
from services.timezone_service import local_business_date, utc_now

_BARCODES = iter(f"62812{n:07d}" for n in range(1, 500))


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def make_product(db, *, stock=20, price=10.0, **extra) -> Product:
    product = Product(name=extra.pop("name", "منتج"), barcode=next(_BARCODES), price=price, stock=stock, buy_price=4, **extra)
    db.add(product)
    await db.flush()
    if stock:
        db.add(StockMovement(product_id=product.id, movement_type="opening_balance", quantity=stock, reference_type="manual"))
    await db.commit()
    # rollback في طلب مرفوض يُنهي صلاحية الكائن، فنحفظ ما يحتاجه sell خارج الـ ORM
    product.line = {"product_id": product.id, "price": float(price)}
    return product


async def sell(client, token, product, quantity=1, **extra):
    return await client.post(
        "/invoices",
        headers=auth(token),
        json={"items": [{**product.line, "quantity": quantity}], **extra},
    )


@pytest_asyncio.fixture
async def supervisor_token(client, db):
    from auth import get_password_hash

    db.add(User(name="مشرف", username="sup", hashed_password=get_password_hash("supervisor1"), role="supervisor", is_active=True))
    await db.commit()
    return (await client.post("/auth/login", data={"username": "sup", "password": "supervisor1"})).json()["access_token"]


# ── التوكنات والصلاحيات ──────────────────────────────────────────────────────

async def test_logout_revokes_the_token_on_the_server(client, cashier_token):
    assert (await client.get("/users/me", headers=auth(cashier_token))).status_code == 200
    assert (await client.post("/auth/logout", headers=auth(cashier_token))).status_code == 200
    client.cookies.clear()
    assert (await client.get("/users/me", headers=auth(cashier_token))).status_code == 401


async def test_logout_without_a_valid_token_still_succeeds(client):
    assert (await client.post("/auth/logout", headers=auth("garbage"))).status_code == 200


@pytest.mark.parametrize("change", [{"password": "new-password-1"}, {"role": "supervisor"}])
async def test_password_or_role_change_invalidates_existing_tokens(client, db, admin_token, cashier_token, change):
    cashier = (await db.execute(select(User).where(User.username == "test_cashier"))).scalar_one()
    assert (await client.put(f"/users/{cashier.id}", headers=auth(admin_token), json=change)).status_code == 200
    assert (await client.get("/users/me", headers=auth(cashier_token))).status_code == 401


async def test_last_admin_is_protected(client, db, admin_token):
    admin = (await db.execute(select(User).where(User.username == "test_admin"))).scalar_one()
    for change in ({"role": "cashier"}, {"is_active": False}):
        assert (await client.put(f"/users/{admin.id}", headers=auth(admin_token), json=change)).status_code == 409
    assert (await client.delete(f"/users/{admin.id}", headers=auth(admin_token))).status_code == 409


async def test_user_input_is_validated(client, admin_token):
    base = {"name": "x", "username": "newuser", "password": "long-enough-1"}
    assert (await client.post("/users", headers=auth(admin_token), json={**base, "role": "superuser"})).status_code == 422
    assert (await client.post("/users", headers=auth(admin_token), json={**base, "password": "123"})).status_code == 422


async def test_paired_phone_token_can_only_read_products(client, db, admin_token):
    """توكن الـ QR لمدير لا يعطي من يمسكه صلاحيات المدير."""
    opened = (await client.post("/sessions/open", headers=auth(admin_token))).json()
    boot = (
        await client.post("/sessions/mobile-bootstrap", headers=auth(admin_token), json={"session_token": opened["session_token"]})
    ).json()
    client.cookies.clear()
    paired = await client.post("/sessions/mobile-bootstrap/consume", json={"bootstrap_token": boot["bootstrap_token"]})
    assert paired.status_code == 200, paired.text
    phone = auth(paired.json()["access_token"])

    assert (await client.get("/products?sellable_only=true", headers=phone)).status_code == 200
    assert (await client.get("/users/me", headers=phone)).status_code == 200
    for path in ("/users", "/invoices", "/customers", "/audit-logs", "/customers/search?q=05"):
        assert (await client.get(path, headers=phone)).status_code == 403, path
    assert (await client.post("/products", headers=phone, json={"name": "x", "price": 1})).status_code == 403
    # الرمز يُستخدم مرة واحدة
    again = await client.post("/sessions/mobile-bootstrap/consume", json={"bootstrap_token": boot["bootstrap_token"]})
    assert again.status_code == 404


def test_example_secret_key_is_rejected(monkeypatch):
    import auth as auth_module

    for value in ("change-this-to-a-long-random-secret", "short", ""):
        monkeypatch.setenv("SECRET_KEY", value)
        with pytest.raises(RuntimeError):
            auth_module._load_secret_key()


async def test_spoofed_forwarded_header_does_not_bypass_login_rate_limit(client):
    for n in range(10):
        resp = await client.post(
            "/auth/login", data={"username": "x", "password": "y"}, headers={"X-Forwarded-For": f"10.0.0.{n}"}
        )
        assert resp.status_code == 401
    blocked = await client.post("/auth/login", data={"username": "x", "password": "y"}, headers={"X-Forwarded-For": "10.9.9.9"})
    assert blocked.status_code == 429


# ── الفواتير ─────────────────────────────────────────────────────────────────

async def test_cashier_discount_is_capped_but_supervisor_is_not(client, db, cashier_token, supervisor_token):
    product = await make_product(db)
    assert (await sell(client, cashier_token, product, 10, discount=10)).status_code == 200
    assert (await sell(client, cashier_token, product, 1, discount=1.01)).status_code == 403
    assert (await sell(client, supervisor_token, product, 1, discount=5)).status_code == 200


async def test_credit_invoice_requires_a_customer(client, db, cashier_token):
    product = await make_product(db)
    assert (await sell(client, cashier_token, product, is_paid=False)).status_code == 400
    assert (await sell(client, cashier_token, product, is_paid=False, customer_name="أحمد")).status_code == 200


async def test_invoice_has_store_local_business_date(client, db, cashier_token):
    product = await make_product(db)
    invoice_id = (await sell(client, cashier_token, product)).json()["id"]
    invoice = (await db.execute(select(Invoice).where(Invoice.id == invoice_id))).scalar_one()
    assert invoice.business_date == local_business_date()


async def test_timestamps_carry_their_utc_offset(client, db, admin_token):
    """بدون الإزاحة كان المتصفح يعرض وقت الفاتورة والمرتجع متأخراً 2-3 ساعات."""
    from datetime import datetime

    product = await make_product(db)
    invoice = (await sell(client, admin_token, product, 2)).json()
    await do_return(client, admin_token, invoice, 1)
    headers = auth(admin_token)
    listed = (await client.get("/invoices", headers=headers)).json()["items"][0]
    returned = (await client.get(f"/returns/invoice/{invoice['id']}", headers=headers)).json()[0]
    movement = (await client.get("/inventory/movements", headers=headers)).json()[0]
    for row in (invoice, listed, returned, movement):
        moment = datetime.fromisoformat(row["created_at"])
        assert moment.utcoffset() is not None
        assert abs(moment.replace(tzinfo=None) - moment.utcoffset() - utc_now()) < timedelta(minutes=5)


def test_business_date_follows_daylight_saving():
    from datetime import date, datetime

    # 21:30 UTC = 23:30 شتاءً (نفس اليوم) و00:30 صيفاً (اليوم التالي)
    assert local_business_date(datetime(2026, 1, 10, 21, 30)) == date(2026, 1, 10)
    assert local_business_date(datetime(2026, 7, 10, 21, 30)) == date(2026, 7, 11)


async def test_offline_uuid_of_another_cashier_is_not_disclosed(client, db, admin_token, cashier_token):
    product = await make_product(db)
    assert (await sell(client, admin_token, product, offline_uuid="u-1", customer_phone="0590000000")).status_code == 200
    assert (await sell(client, cashier_token, product, offline_uuid="u-1")).status_code == 403


async def test_pagination_rejects_bad_values(client, admin_token):
    for query in ("page=0", "page=-1", "size=0"):
        assert (await client.get(f"/invoices?{query}", headers=auth(admin_token))).status_code == 422


async def test_csv_export_neutralizes_formulas(client, db, admin_token):
    product = await make_product(db)
    await sell(client, admin_token, product, customer_name='=HYPERLINK("http://evil","x")')
    body = (await client.get("/invoices/export/csv", headers=auth(admin_token))).text
    assert "'=HYPERLINK" in body
    assert ',"=HYPERLINK' not in body and ",=HYPERLINK" not in body


async def test_cancel_restores_stock_batches_and_writes_audit(client, db, cashier_token, supervisor_token):
    product = await make_product(db, stock=10, track_batch=True)
    batch = ProductBatch(product_id=product.id, received_quantity=10, available_quantity=10, purchase_price=4)
    db.add(batch)
    await db.commit()
    invoice_id = (await sell(client, cashier_token, product, 4)).json()["id"]
    await db.refresh(batch)
    assert float(batch.available_quantity) == 6

    url = f"/invoices/{invoice_id}/cancel"
    assert (await client.post(url, headers=auth(cashier_token), json={"reason": "خطأ"})).status_code == 403
    assert (await client.post(url, headers=auth(supervisor_token), json={"reason": " "})).status_code == 422
    assert (await client.post(url, headers=auth(supervisor_token), json={"reason": "إدخال خاطئ"})).status_code == 200
    assert (await client.post(url, headers=auth(supervisor_token), json={"reason": "مرة ثانية"})).status_code == 409

    await db.refresh(product)
    await db.refresh(batch)
    assert float(product.stock) == 10 and float(batch.available_quantity) == 10
    assert await ledger_mismatches(db) == []
    entry = (await db.execute(select(AuditLog).where(AuditLog.action == "invoice.cancel"))).scalar_one()
    assert entry.entity_id == invoice_id and "إدخال خاطئ" in entry.after_json and entry.request_id


async def test_invoice_with_returns_cannot_be_cancelled(client, db, admin_token):
    product = await make_product(db)
    invoice = (await sell(client, admin_token, product, 3)).json()
    await client.post(
        "/returns", headers=auth(admin_token),
        json={"invoice_id": invoice["id"], "items": [{"invoice_item_id": invoice["items"][0]["id"], "quantity": 1}]},
    )
    resp = await client.post(f"/invoices/{invoice['id']}/cancel", headers=auth(admin_token), json={"reason": "محاولة"})
    assert resp.status_code == 409
    fresh = (await client.get(f"/invoices/{invoice['id']}", headers=auth(admin_token))).json()
    assert fresh["is_cancelled"] is False


async def test_purchase_is_confirmed_once_and_then_cannot_be_cancelled(live):
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=0)
        supplier = Supplier(name="مورد")
        session.add(supplier)
        await session.commit()
    body = {"supplier_id": supplier.id, "purchase_date": "2026-07-01T10:00:00",
            "items": [{"product_id": product.id, "quantity": 5, "purchase_price": 4}]}
    ids = []
    for number in ("S-1", "S-2"):
        created = await http.post("/purchases", headers=auth(token), json={**body, "invoice_number": number})
        assert created.status_code == 200, created.text
        ids.append(created.json()["id"])

    responses = await asyncio.gather(*(http.post(f"/purchases/{ids[0]}/confirm", headers=auth(token)) for _ in range(4)))
    assert sorted(r.status_code for r in responses) == [200, 400, 400, 400]
    assert (await http.post(f"/purchases/{ids[0]}/cancel", headers=auth(token))).status_code == 400
    assert (await http.post(f"/purchases/{ids[1]}/cancel", headers=auth(token))).status_code == 200
    assert (await http.post(f"/purchases/{ids[1]}/confirm", headers=auth(token))).status_code == 400
    async with maker() as session:
        assert float((await session.execute(select(Product.stock))).scalar_one()) == 5
        assert await ledger_mismatches(session) == []


# ── المرتجعات ────────────────────────────────────────────────────────────────

async def do_return(client, token, invoice, quantity, **extra):
    return await client.post(
        "/returns", headers=auth(token),
        json={"invoice_id": invoice["id"], "items": [{"invoice_item_id": invoice["items"][0]["id"], "quantity": quantity}], **extra},
    )


async def test_refund_is_prorated_by_the_invoice_discount(client, db, admin_token):
    """بيع 3 × 10 بخصم 10: الزبون دفع 20، فلا يسترد أكثر من 20 مهما قُسّم الإرجاع."""
    product = await make_product(db)
    invoice = (await sell(client, admin_token, product, 3, discount=10)).json()
    refunds = [(await do_return(client, admin_token, invoice, 1)).json()["total_refunded"] for _ in range(3)]
    assert refunds == [6.67, 6.67, 6.66]
    fresh = (await client.get(f"/invoices/{invoice['id']}", headers=auth(admin_token))).json()
    assert fresh["returned_amount"] == 20 and fresh["is_returned"] is True
    assert (await do_return(client, admin_token, invoice, 1)).status_code == 400
    assert await ledger_mismatches(db) == []


async def test_cashier_return_limits(client, db, cashier_token, supervisor_token):
    product = await make_product(db, price=150)
    big = (await sell(client, cashier_token, product, 2)).json()
    assert (await do_return(client, cashier_token, big, 2)).status_code == 403
    assert (await do_return(client, supervisor_token, big, 2)).status_code == 200

    old = (await sell(client, cashier_token, product, 1)).json()
    row = (await db.execute(select(Invoice).where(Invoice.id == old["id"]))).scalar_one()
    row.created_at = utc_now() - timedelta(days=15)
    await db.commit()
    assert (await do_return(client, cashier_token, old, 1)).status_code == 403
    assert (await do_return(client, supervisor_token, old, 1)).status_code == 200


async def test_rejected_return_changes_nothing(client, db, admin_token):
    product = await make_product(db)
    invoice = (await sell(client, admin_token, product, 2)).json()
    assert (await do_return(client, admin_token, invoice, 3)).status_code == 400
    assert (await do_return(client, admin_token, invoice, 1, refund_method="bitcoin")).status_code == 422
    await db.refresh(product)
    assert float(product.stock) == 18


# ── سجل المخزون والتدقيق ─────────────────────────────────────────────────────

async def test_every_stock_change_goes_through_the_ledger(client, db, admin_token):
    headers = auth(admin_token)
    created = (await client.post("/products", headers=headers, json={"barcode": "6281234567895", "name": "حليب", "price": 5, "stock": 12})).json()
    edited = await client.put(f"/products/{created['id']}", headers=headers, json={"stock": 7.0, "price": 6, "name": None})
    assert edited.status_code == 200, edited.text
    assert edited.json()["stock"] == 7 and edited.json()["name"] == "حليب"

    types = (
        await db.execute(select(StockMovement.movement_type, StockMovement.quantity).order_by(StockMovement.id))
    ).all()
    assert [(t, float(q)) for t, q in types] == [("opening_balance", 12.0), ("adjustment_out", 5.0)]
    assert (await client.get("/inventory/ledger-check", headers=headers)).json() == {"ok": True, "mismatches": []}

    log = (await client.get("/audit-logs?entity_type=product", headers=headers)).json()
    assert [item["action"] for item in log["items"]] == ["product.update", "product.create"]
    assert log["items"][0]["before"]["price"] == 5 and log["items"][0]["after"]["price"] == 6


async def test_audit_log_is_admin_only_and_never_stores_passwords(client, db, admin_token, supervisor_token):
    await client.post("/users", headers=auth(admin_token), json={"name": "n", "username": "n1", "password": "secret-pass-9"})
    assert (await client.get("/audit-logs", headers=auth(supervisor_token))).status_code == 403
    rows = (await db.execute(select(AuditLog))).scalars().all()
    assert rows and all("secret-pass-9" not in f"{row.after_json}{row.before_json}" for row in rows)


# ── تيليجرام، الأخطاء، الـ headers ───────────────────────────────────────────

async def test_telegram_alerts_escape_html(monkeypatch):
    import telegram_alerts

    sent = []

    async def fake_send(message, **_):
        sent.append(message)
        return True

    monkeypatch.setattr(telegram_alerts, "send_alert", fake_send)
    await telegram_alerts.alert_low_stock("<b>شاي & سكر</b>", "123", 1, 5)
    assert "&lt;b&gt;شاي &amp; سكر&lt;/b&gt;" in sent[0]


def test_log_redaction():
    from services.request_context import redact

    text = redact("GET https://api.telegram.org/bot123456789:AAF3kq9_abcdefghijklmnopqrstu/getMe and /ws/8f14e45f-ceea-467f")
    assert "AAF3kq9" not in text and "8f14e45f" not in text


async def test_unexpected_errors_hide_details_and_carry_a_reference(client, db, admin_token, monkeypatch):
    import routers.invoices as invoices

    async def boom(*_, **__):
        raise ValueError("secret internal detail")

    monkeypatch.setattr(invoices, "allocate_invoice_item_batches", boom)
    product = await make_product(db)
    resp = await sell(client, admin_token, product)
    assert resp.status_code == 500
    assert "secret internal detail" not in resp.text
    assert resp.json()["request_id"] == resp.headers["x-request-id"]


async def test_security_headers(client):
    headers = (await client.get("/health")).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'self'" in headers["content-security-policy"]


# ── التزامن: قاعدة ملف حقيقية واتصال مستقل لكل طلب ───────────────────────────

@pytest_asyncio.fixture
async def live(client, tmp_path):
    """نفس التطبيق لكن بقاعدة ملف أنشأتها الـ migrations، كما في التشغيل الفعلي."""
    from auth import create_access_token, get_password_hash
    from database import _sqlite_async_pragmas, get_db
    from services.db_migrations import upgrade_database
    from sqlalchemy import event

    path = tmp_path / "live.db"
    await asyncio.to_thread(upgrade_database, f"sqlite:///{path.as_posix()}")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    event.listen(engine.sync_engine, "connect", _sqlite_async_pragmas)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app = client._transport.app

    async def independent_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = independent_db
    async with maker() as session:
        user = User(name="مدير", username="boss", hashed_password=get_password_hash("boss-pass-1"), role="admin", is_active=True, token_version=0)
        session.add(user)
        await session.commit()
        token = create_access_token(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, maker, token, app
    await engine.dispose()


async def test_concurrent_sales_never_oversell(live):
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=5)
    responses = await asyncio.gather(*(sell(http, token, product) for _ in range(12)))
    assert sorted(r.status_code for r in responses) == [200] * 5 + [400] * 7
    async with maker() as session:
        assert float((await session.execute(select(Product.stock))).scalar_one()) == 0
        assert await ledger_mismatches(session) == []


async def test_concurrent_returns_cannot_refund_twice(live):
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=5)
    invoice = (await sell(http, token, product, 1)).json()
    responses = await asyncio.gather(*(do_return(http, token, invoice, 1) for _ in range(6)))
    assert sorted(r.status_code for r in responses) == [200] + [400] * 5
    async with maker() as session:
        assert float((await session.execute(select(Product.stock))).scalar_one()) == 5


async def test_concurrent_offline_sync_creates_one_invoice(live):
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=50)
    responses = await asyncio.gather(*(sell(http, token, product, offline_uuid="same-uuid") for _ in range(6)))
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["id"] for r in responses}) == 1
    async with maker() as session:
        assert (await session.execute(select(func.count(Invoice.id)))).scalar_one() == 1
        assert float((await session.execute(select(Product.stock))).scalar_one()) == 49


async def test_sync_continues_after_a_failed_invoice(live):
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=2)
    item = {"product_id": product.id, "price": 10.0}
    body = [
        {"items": [{**item, "quantity": 99}], "offline_uuid": "a"},
        {"items": [{**item, "quantity": 1}], "offline_uuid": "b"},
    ]
    results = (await http.post("/invoices/sync", headers=auth(token), json=body)).json()
    assert [r["status"] for r in results] == ["error", "ok"]


# ── WebSocket ────────────────────────────────────────────────────────────────

async def test_websocket_requires_the_session_owners_token(live):
    from auth import create_access_token, get_password_hash
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    http, maker, token, app = live
    session_token = (await http.post("/sessions/open", headers=auth(token))).json()["session_token"]
    async with maker() as session:
        product = await make_product(session, stock=5)
        barcode = "6281234567895"
        (await session.get(Product, product.id)).barcode = barcode
        other = User(name="آخر", username="other", hashed_password=get_password_hash("other-pass-1"), role="cashier", is_active=True, token_version=0)
        session.add(other)
        await session.commit()
        other_token, other_id = create_access_token(other), other.id

    def exercise():
        ws_client = TestClient(app)
        for first in ({"type": "ping"}, {"type": "auth", "token": "bad"}, {"type": "auth", "token": other_token}):
            with ws_client.websocket_connect(f"/ws/{session_token}") as ws:
                ws.send_json(first)
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_json()
                assert closed.value.code == 4001

        with ws_client.websocket_connect(f"/ws/{session_token}") as ws:
            ws.send_json({"type": "auth", "token": token})
            ws.send_text("not json")  # لا يُسقط الاتصال
            ws.send_json({"type": "scan_barcode", "barcode": barcode, "scan_id": "s1"})
            message = ws.receive_json()
            assert message["type"] == "product_found" and message["product"]["id"] == product.id
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    assert other_id
    await asyncio.to_thread(exercise)


# ── الـ migrations ───────────────────────────────────────────────────────────

def test_migrations_match_the_models(tmp_path):
    from alembic import command
    from services.db_migrations import build_config, upgrade_database

    url = f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}"
    assert upgrade_database(url) is True
    assert upgrade_database(url) is False
    command.check(build_config(url))


def _legacy_database(path) -> None:
    """يحاكي قاعدة أتلفها مساعد التوافق القديم: الـ FKs تشير إلى products_legacy المحذوف."""
    from services.db_migrations import build_config

    from alembic import command

    command.upgrade(build_config(f"sqlite:///{path.as_posix()}"), "0001_flowpos_baseline")
    db = sqlite3.connect(path)
    db.execute("INSERT INTO products (id, name, barcode, price, stock, is_active, created_at) VALUES (1, 'قديم', '111', 5, 8, 1, '2026-03-01 10:00:00')")
    db.execute("INSERT INTO invoices (id, final_total, created_at) VALUES (1, 10, '2026-07-10 21:30:00')")
    db.execute("INSERT INTO invoice_items (invoice_id, product_id, quantity, price, subtotal) VALUES (1, 1, 2, 5, 10)")
    db.execute("INSERT INTO stock_movements (product_id, movement_type, quantity, reference_type, created_at) VALUES (1, 'sale', 2, 'invoice', '2026-07-10 21:30:00')")
    db.execute("UPDATE alembic_version SET version_num = '067ff553ad01'")
    db.commit()
    db.execute("ALTER TABLE products RENAME TO products_legacy")
    ddl = db.execute("SELECT sql FROM sqlite_master WHERE name = 'products_legacy'").fetchone()[0]
    db.execute(ddl.replace('"products_legacy"', "products"))
    db.execute("INSERT INTO products SELECT * FROM products_legacy")
    db.execute("DROP TABLE products_legacy")
    db.commit()
    with pytest.raises(sqlite3.OperationalError, match="products_legacy"):
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("INSERT INTO invoice_items (invoice_id, product_id, quantity, price, subtotal) VALUES (1, 1, 1, 5, 5)")
    db.close()


def test_upgrade_repairs_a_broken_legacy_database(tmp_path):
    from services.db_migrations import upgrade_database

    path = tmp_path / "legacy.db"
    _legacy_database(path)
    assert upgrade_database(f"sqlite:///{path.as_posix()}") is True
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1

    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("INSERT INTO invoice_items (invoice_id, product_id, quantity, price, subtotal) VALUES (1, 1, 1, 5, 5)")
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.execute("SELECT stock FROM products").fetchone()[0] == 8
    # 8 حالياً بعد بيع 2 ← الافتتاحي 10
    assert db.execute("SELECT quantity FROM stock_movements WHERE movement_type = 'opening_balance'").fetchone()[0] == 10
    assert db.execute("SELECT business_date FROM invoices").fetchone()[0] == "2026-07-11"
    db.close()


def test_failed_upgrade_restores_the_original_data(tmp_path, monkeypatch):
    from services import db_migrations

    path = tmp_path / "legacy.db"
    _legacy_database(path)

    def half_done(*_):
        db = sqlite3.connect(path)
        db.execute("DELETE FROM products")
        db.commit()
        db.close()
        raise RuntimeError("disk full")

    monkeypatch.setattr(db_migrations.command, "upgrade", half_done)
    with pytest.raises(db_migrations.MigrationError):
        db_migrations.upgrade_database(f"sqlite:///{path.as_posix()}")
    db = sqlite3.connect(path)
    assert db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
    db.close()


def test_installed_app_reads_secrets_from_its_config_folder(tmp_path, monkeypatch):
    from services import env_loader

    (tmp_path / env_loader.CONFIG_ENV_NAME).write_text("FLOWPOS_TEST_ONLY_VALUE=from-config\n", encoding="utf-8")
    monkeypatch.setenv("FLOWPOS_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FLOWPOS_TEST_ONLY_VALUE", raising=False)
    env_loader.load_env_files()
    assert os.environ.pop("FLOWPOS_TEST_ONLY_VALUE") == "from-config"


def test_installer_build_leaves_secrets_out_unless_asked(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "launcher" / "scripts" / "build_backend_sidecar.py"
    spec = importlib.util.spec_from_file_location("build_backend_sidecar", script)
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)

    source = tmp_path / ".env"
    source.write_text("TELEGRAM_BOT_TOKEN=secret-token\nENABLE_TELEGRAM_POLLING=true\nGROQ_API_KEY=k\n", encoding="utf-8")
    for name in ("TELEGRAM_BOT_TOKEN", "GROQ_API_KEY", "GEMINI_API_KEY", "FLOWPOS_EMBED_SECRETS"):
        monkeypatch.delenv(name, raising=False)
    bundled = build.build_sanitized_runtime_env(source, tmp_path / "out").read_text(encoding="utf-8")
    assert "secret-token" not in bundled and "GROQ" not in bundled
    assert "ENABLE_TELEGRAM_POLLING=true" in bundled

    monkeypatch.setenv("FLOWPOS_EMBED_SECRETS", "1")
    embedded = build.build_sanitized_runtime_env(source, tmp_path / "out2").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN=secret-token" in embedded and "GROQ_API_KEY=k" in embedded
