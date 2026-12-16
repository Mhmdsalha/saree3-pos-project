"""router: /invoices/* و /sessions/*"""
import asyncio
import csv
import html
import io
import logging
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, case, func, func as sqlfunc, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from database import get_db
from models import (
    Customer,
    Invoice,
    InvoiceItem,
    InvoiceItemBatchAllocation,
    InvoiceReturn,
    Product,
    User,
)
from models import Session as CashierSession
from auth import SCOPE_SCANNER, create_access_token
from schemas import InvoiceCancel, InvoiceCreate, InvoiceOut, SessionOut
from routers.deps import get_current_user, require_manager
import telegram_alerts
from services import audit_service, store_policy
from services.customer_telegram_service import get_or_create_customer, normalize_phone_number
from services.inventory_service import (
    allocate_invoice_item_batches,
    change_product_stock,
    create_stock_movement,
    normalize_product_quantity,
    restore_invoice_item_batches,
)
from services.invoice_service import (
    apply_invoice_search as svc_apply_invoice_search,
    build_invoice_conditions as svc_build_invoice_conditions,
    csv_safe,
    ensure_invoice_access as svc_ensure_invoice_access,
    invoice_to_detail_dict,
    invoice_to_dict as svc_invoice_to_dict,
    q2 as svc_q2,
    q3 as svc_q3,
    session_last_seen as svc_session_last_seen,
)
from services.invoice_pdf import build_invoice_pdf
from services.launcher_service import get_store_branding
from services.timezone_service import to_local, utc_now

logger = logging.getLogger(__name__)

_SESSION_STALE_SECONDS = 300
_MOBILE_BOOTSTRAP_TTL_MINUTES = 5


sessions_router = APIRouter(prefix="/sessions", tags=["sessions"])

@sessions_router.post("/open", response_model=SessionOut)
async def open_session(db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    existing = (await db.execute(
        select(CashierSession).where(CashierSession.user_id == user.id, CashierSession.is_active == True)
    )).scalar_one_or_none()
    if existing:
        last_seen = svc_session_last_seen(existing)
        if last_seen and (utc_now() - last_seen).total_seconds() > _SESSION_STALE_SECONDS:
            existing.is_active = False
            existing.closed_at = last_seen
            existing.disconnect_reason = "timeout"
            existing.is_abnormal = True
            await db.commit()
        else:
            return existing
    session = CashierSession(
        user_id=user.id,
        session_token=str(uuid.uuid4()),
        last_activity_at=None,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session

@sessions_router.post("/close")
async def close_session(db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    session = (await db.execute(
        select(CashierSession).where(CashierSession.user_id == user.id, CashierSession.is_active == True)
    )).scalar_one_or_none()
    if session:
        session.is_active = False
        session.closed_at = utc_now()
        session.disconnect_reason = "manual_close"
        session.is_abnormal = False
        session.mobile_bootstrap_token = None
        session.mobile_bootstrap_expires_at = None
        await db.commit()
    return {"ok": True}


@sessions_router.post("/mobile-bootstrap")
async def create_mobile_bootstrap(
    session_token: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    session = (
        await db.execute(
            select(CashierSession).where(
                CashierSession.user_id == user.id,
                CashierSession.session_token == session_token,
                CashierSession.is_active == True,
            )
        )
    ).scalar_one_or_none()
    if not session:
        raise HTTPException(404, "جلسة الكاشير غير موجودة أو لم تعد نشطة")

    now = utc_now()
    session.mobile_bootstrap_token = secrets.token_urlsafe(24)
    session.mobile_bootstrap_expires_at = now + timedelta(minutes=_MOBILE_BOOTSTRAP_TTL_MINUTES)
    session.last_activity_at = now
    await db.commit()
    return {
        "bootstrap_token": session.mobile_bootstrap_token,
        "expires_at": session.mobile_bootstrap_expires_at.isoformat() if session.mobile_bootstrap_expires_at else None,
    }


@sessions_router.post("/mobile-bootstrap/consume")
async def consume_mobile_bootstrap(
    bootstrap_token: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
):
    token = str(bootstrap_token or "").strip()
    if not token:
        raise HTTPException(400, "رمز الربط غير صالح")

    row = (
        await db.execute(
            select(CashierSession, User)
            .join(User, User.id == CashierSession.user_id)
            .where(
                CashierSession.mobile_bootstrap_token == token,
                CashierSession.is_active == True,
            )
        )
    ).first()

    if not row:
        raise HTTPException(404, "طلب ربط الجوال غير موجود أو تم استخدامه")

    session, user = row
    now = utc_now()
    if not user.is_active:
        session.mobile_bootstrap_token = None
        session.mobile_bootstrap_expires_at = None
        await db.commit()
        raise HTTPException(403, "الحساب موقوف")

    if not session.mobile_bootstrap_expires_at or session.mobile_bootstrap_expires_at < now:
        session.mobile_bootstrap_token = None
        session.mobile_bootstrap_expires_at = None
        await db.commit()
        raise HTTPException(410, "انتهت صلاحية طلب ربط الجوال")

    # الجوال يحصل على توكن مسح فقط، لا على صلاحيات حساب الكاشير كاملة
    access_token = create_access_token(user, scope=SCOPE_SCANNER)
    session.mobile_bootstrap_token = None
    session.mobile_bootstrap_expires_at = None
    session.last_activity_at = now
    await db.commit()
    return {
        "access_token": access_token,
        "session_token": session.session_token,
        "user": {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "role": user.role,
            "phone": user.phone,
            "cashier_number": user.cashier_number,
            "is_active": user.is_active,
        },
    }


# ── Invoices ──────────────────────────────────────────────────────────────────
router = APIRouter(prefix="/invoices", tags=["invoices"])
VALID_PAYMENT_METHODS = {"cash", "card", "digital"}




@router.get("")
async def get_invoices(
    page: int = Query(default=1, ge=1), size: int = Query(default=50, ge=1, le=200),
    month: str | None = None, status: str | None = None,
    payment_method: str | None = None, cashier_id: int | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db), user=Depends(get_current_user),
):
    offset = (page - 1) * size
    opts = [selectinload(Invoice.items).selectinload(InvoiceItem.product), selectinload(Invoice.cashier)]
    conditions = svc_build_invoice_conditions(user, month, status, payment_method, cashier_id)

    live = Invoice.is_cancelled == False  # noqa: E712
    remaining = Invoice.final_total - sqlfunc.coalesce(Invoice.returned_amount, 0)
    net = case((remaining > 0, remaining), else_=0)
    # بطاقات الملخص تُحسب على كل الفواتير المطابقة للفلتر، لا على الصفحة المعروضة فقط
    count_q = select(
        sqlfunc.count(Invoice.id),
        sqlfunc.count(case((and_(live, Invoice.is_paid == True), 1))),  # noqa: E712
        sqlfunc.count(case((and_(live, Invoice.is_paid == False), 1))),  # noqa: E712
        sqlfunc.count(case((Invoice.is_cancelled == True, 1))),  # noqa: E712
        sqlfunc.coalesce(sqlfunc.sum(case((live, net), else_=0)), 0),
    )
    data_q  = select(Invoice).options(*opts).order_by(Invoice.created_at.desc())

    if conditions:
        count_q = count_q.where(and_(*conditions))
        data_q  = data_q.where(and_(*conditions))
    if search:
        count_q = svc_apply_invoice_search(count_q, search)
        data_q  = svc_apply_invoice_search(data_q,  search)

    total_count, paid_count, unpaid_count, cancelled_count, net_sum = (await db.execute(count_q)).one()
    invoices    = (await db.execute(data_q.offset(offset).limit(size))).scalars().all()

    return {
        "items":    [svc_invoice_to_dict(inv) for inv in invoices],
        "total":    total_count,
        "page":     page,
        "size":     size,
        "pages":    (total_count + size - 1) // size if total_count else 1,
        "has_next": page * size < total_count,
        "has_prev": page > 1,
        "summary": {
            "invoices": total_count,
            "paid": paid_count,
            "unpaid": unpaid_count,
            "cancelled": cancelled_count,
            "net": round(float(net_sum or 0), 2),
        },
    }


@router.get("/export/csv")
async def export_invoices_csv(
    month: str | None = None,
    status: str | None = None,
    payment_method: str | None = None,
    cashier_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_manager),
):
    """تصدير الفواتير كملف CSV — للمدير والمشرف فقط"""
    opts = [selectinload(Invoice.items).selectinload(InvoiceItem.product),
            selectinload(Invoice.cashier)]
    conditions = svc_build_invoice_conditions(user, month, status, payment_method, cashier_id)

    data_q = select(Invoice).options(*opts).order_by(Invoice.created_at.desc())
    if conditions:
        data_q = data_q.where(and_(*conditions))

    invoices = (await db.execute(data_q)).scalars().all()

    # ── بناء CSV ──────────────────────────────────────────────────────────────
    output = io.StringIO()
    # BOM لدعم Excel مع Arabic
    output.write('\ufeff')
    writer = csv.writer(output)

    # الهيدر
    writer.writerow([
        "رقم الفاتورة", "التاريخ", "الوقت", "الكاشير", "العميل", "الهاتف",
        "طريقة الدفع", "المجموع", "الخصم", "الإجمالي",
        "مدفوعة", "ملغاة", "المنتجات",
    ])

    pay_map = {"cash": "نقدي", "card": "بطاقة", "digital": "رقمي"}

    for inv in invoices:
        products_summary = " | ".join(
            f"{it.product.name if it.product else f'#{it.product_id}'} ×{float(it.quantity or 0):.1f}"
            for it in inv.items
        )
        # تحويل التوقيت UTC → محلي
        local_dt = to_local(inv.created_at) or inv.created_at
        date_str   = local_dt.strftime("%Y-%m-%d")   # 2025-03-21
        time_str   = local_dt.strftime("%H:%M:%S")   # 14:30:00
        writer.writerow([
            inv.id,
            date_str,
            time_str,
            csv_safe(inv.cashier.name if inv.cashier else "—"),
            csv_safe(inv.customer_name or "—"),
            csv_safe(inv.customer_phone or "—"),
            pay_map.get(inv.payment_method, inv.payment_method),
            f"{float(inv.total or 0):.2f}",
            f"{float(inv.discount or 0):.2f}",
            f"{float(inv.final_total or 0):.2f}",
            "نعم" if inv.is_paid      else "لا",
            "نعم" if inv.is_cancelled else "لا",
            csv_safe(products_summary),
        ])

    output.seek(0)
    filename = f"invoices_{month or 'all'}_{utc_now().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{invoice_id}/send-customer-telegram")
async def send_invoice_to_customer(
    invoice_id: int,
    chat_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    raise HTTPException(
        410,
        "تم إيقاف هذا المسار القديم. استخدم إرسال PDF عبر تيليجرام بعد تفعيل العميل.",
    )


@router.post("/{invoice_id}/send-telegram-pdf")
async def send_invoice_pdf_to_customer(
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    invoice = (
        await db.execute(
            select(Invoice)
            .where(Invoice.id == invoice_id)
            .options(selectinload(Invoice.items).selectinload(InvoiceItem.product), selectinload(Invoice.cashier))
        )
    ).scalar_one_or_none()
    if not invoice:
        raise HTTPException(404, "الفاتورة غير موجودة")

    svc_ensure_invoice_access(invoice, user)

    if not invoice.customer_phone:
        raise HTTPException(400, "رقم هاتف العميل غير متوفر على الفاتورة")

    customer = (
        await db.execute(select(Customer).where(Customer.phone_number == normalize_phone_number(invoice.customer_phone)))
    ).scalar_one_or_none()
    if not customer or not customer.telegram_chat_id or customer.telegram_activation_status != "activated":
        raise HTTPException(400, "هذا العميل غير مفعل على تيليجرام بعد")

    payload = svc_invoice_to_dict(invoice)
    branding = await get_store_branding(db)
    currency_label = str(branding.get("currency") or "").strip() or "ر.س"
    pdf_bytes = build_invoice_pdf(payload, branding=branding)
    ok = await telegram_alerts.send_document_to_chat(
        customer.telegram_chat_id,
        f"invoice-{invoice.id}.pdf",
        pdf_bytes,
        f"فاتورتك رقم #{invoice.id} بقيمة {float(invoice.final_total or 0):.2f} {currency_label}",
    )

    invoice.invoice_sent_to_telegram = bool(ok)
    invoice.invoice_telegram_sent_at = utc_now() if ok else None
    invoice.invoice_telegram_delivery_status = "sent" if ok else "failed"
    await db.commit()

    if not ok:
        raise HTTPException(503, "تعذر إرسال ملف الفاتورة عبر تيليجرام")

    return {
        "ok": True,
        "invoice_id": invoice.id,
        "sent_at": invoice.invoice_telegram_sent_at.isoformat() if invoice.invoice_telegram_sent_at else None,
        "status": invoice.invoice_telegram_delivery_status,
    }


@router.post("/sync")
async def sync_offline_invoices(
    data_list: list[InvoiceCreate],
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """مزامنة مجموعة فواتير (أوفلاين) دفعة واحدة"""
    results = []
    for data in data_list:
        try:
            res = await create_invoice(data=data, db=db, user=user)
            results.append({"status": "ok", "offline_uuid": data.offline_uuid, "id": res["id"]})
        except HTTPException as e:
            results.append({"status": "error", "offline_uuid": data.offline_uuid, "detail": e.detail})
            # create_invoice تعمل rollback فتنتهي صلاحية كائن المستخدم؛ بدون refresh تفشل كل الفواتير التالية
            await db.refresh(user)
        except Exception:
            logger.exception("offline invoice sync failed (offline_uuid=%s)", data.offline_uuid)
            await db.rollback()
            await db.refresh(user)
            results.append({
                "status": "error", "offline_uuid": data.offline_uuid, "detail": "تعذرت مزامنة هذه الفاتورة، ستُعاد المحاولة",
            })
    return results


@router.post("")
async def create_invoice(
    data: InvoiceCreate,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    # ── التحقق من تكرار الفاتورة (الأوفلاين) ──
    if data.offline_uuid:
        existing_offline = (
            await db.execute(
                select(Invoice)
                .where(Invoice.offline_uuid == data.offline_uuid)
                .options(
                    selectinload(Invoice.items).selectinload(InvoiceItem.product),
                    selectinload(Invoice.cashier),
                )
            )
        ).scalar_one_or_none()
        if existing_offline:
            svc_ensure_invoice_access(existing_offline, user)
            return svc_invoice_to_dict(existing_offline)

    try:
        if not data.items:
            raise HTTPException(400, "يجب إضافة بند واحد على الأقل إلى الفاتورة")

        payment_method = str(data.payment_method or "cash").strip().lower()
        if payment_method not in VALID_PAYMENT_METHODS:
            raise HTTPException(400, "طريقة الدفع غير صالحة")

        product_ids = [item.product_id for item in data.items]
        products_map = {
            p.id: p for p in (await db.execute(
                select(Product).where(Product.id.in_(product_ids), Product.is_active == True)
            )).scalars().all()
        }
        prepared_items: list[dict[str, object]] = []
        requested_by_product: dict[int, Decimal] = {}

        for item in data.items:
            p = products_map.get(item.product_id)
            if not p:
                raise HTTPException(404, f"المنتج #{item.product_id} غير موجود أو غير نشط")
            if not p.is_sellable:
                raise HTTPException(400, f"المنتج '{p.name}' غير جاهز للبيع")
            if p.is_weighted:
                unit_price = svc_q2(p.price)
                final_price = svc_q2(item.price)
                if unit_price <= 0:
                    raise HTTPException(400, f"سعر الوحدة للمنتج '{p.name}' غير صالح")
                if final_price <= 0:
                    raise HTTPException(400, f"السعر النهائي للمنتج '{p.name}' يجب أن يكون أكبر من صفر")
                quantity = svc_q3(final_price / unit_price)
                if quantity <= 0:
                    raise HTTPException(400, f"تعذر احتساب الكمية المباعة للمنتج '{p.name}'")
                requested_by_product[p.id] = svc_q3(requested_by_product.get(p.id, Decimal("0")) + quantity)
                prepared_items.append({
                    "product": p,
                    "product_id": item.product_id,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "subtotal": final_price,
                })
                continue
            quantity = normalize_product_quantity(p, item.quantity, label="كمية البيع")
            if quantity <= 0:
                raise HTTPException(400, f"كمية البيع للمنتج '{p.name}' يجب أن تكون أكبر من صفر")
            requested_by_product[p.id] = svc_q3(requested_by_product.get(p.id, Decimal("0")) + quantity)

            prepared_items.append({
                "product": p,
                "product_id": item.product_id,
                "quantity": quantity,
                "unit_price": svc_q2(p.price),
                "subtotal": svc_q2(svc_q2(p.price) * quantity),
            })

        for product_id, requested_quantity in requested_by_product.items():
            p = products_map[product_id]
            available_stock = svc_q3(p.stock)
            if available_stock < requested_quantity:
                raise HTTPException(
                    400,
                    f"مخزون '{p.name}' غير كافٍ — متوفر: {float(available_stock):.3f}، مطلوب: {float(requested_quantity):.3f}",
                )

        discount = float(svc_q2(data.discount or 0))
        total = float(svc_q2(sum(Decimal(str(entry["subtotal"])) for entry in prepared_items)))
        if discount < 0:
            raise HTTPException(400, "الخصم لا يمكن أن يكون سالبًا")
        if discount > total:
            raise HTTPException(400, "الخصم لا يمكن أن يكون أكبر من إجمالي الفاتورة")
        if user.role == "cashier" and discount > 0:
            max_percent = store_policy.cashier_max_discount_percent()
            if svc_q2(discount) > svc_q2(Decimal(str(total)) * Decimal(str(max_percent)) / 100):
                raise HTTPException(403, f"خصم الكاشير محدد بـ {max_percent:g}% من الفاتورة، يلزم مشرف أو مدير لخصم أكبر")
        final = float(svc_q2(max(0.0, total - discount)))

        if not data.is_paid and not ((data.customer_name or "").strip() or (data.customer_phone or "").strip()):
            raise HTTPException(400, "الفاتورة الآجلة تحتاج اسم العميل أو رقم هاتفه")

        invoice = Invoice(
            cashier_id=user.id,
            customer_name=data.customer_name, customer_phone=data.customer_phone,
            payment_method=payment_method,
            total=total, discount=discount, final_total=final,
            notes=data.notes, is_paid=data.is_paid,
            offline_uuid=data.offline_uuid,
        )
        if data.customer_phone:
            customer = await get_or_create_customer(
                db,
                customer_name=data.customer_name,
                phone_number=data.customer_phone,
            )
            invoice.customer_name = customer.customer_name or data.customer_name
            invoice.customer_phone = customer.phone_number
        db.add(invoice)
        await db.flush()

        for prepared in prepared_items:
            p = prepared["product"]
            unit_price = float(prepared["unit_price"])
            quantity = float(prepared["quantity"])
            subtotal = float(prepared["subtotal"])
            invoice_item = InvoiceItem(
                invoice_id=invoice.id, product_id=int(prepared["product_id"]),
                quantity=quantity, price=unit_price,
                subtotal=subtotal,
            )
            db.add(invoice_item)
            await db.flush()
            await change_product_stock(db, p, prepared["quantity"], False)
            used_batch_allocations = await allocate_invoice_item_batches(
                db,
                product=p,
                invoice_item=invoice_item,
                quantity=quantity,
                reference_id=invoice.id,
                created_by=user.id,
                unit_cost=p.buy_price,
                reason=f"بيع عبر الفاتورة #{invoice.id}",
            )
            if not used_batch_allocations:
                await create_stock_movement(
                db,
                product_id=p.id,
                movement_type="sale",
                quantity=quantity,
                unit_cost=p.buy_price,
                reference_type="invoice",
                reference_id=invoice.id,
                created_by=user.id,
                reason=f"بيع عبر الفاتورة #{invoice.id}",
            )

        # ── تحديث إحصائيات الجلسة ──
        session_res = await db.execute(
            select(CashierSession).where(CashierSession.user_id == user.id, CashierSession.is_active == True)
        )
        session = session_res.scalar_one_or_none()
        if session:
            session.invoices_count = (session.invoices_count or 0) + 1
            session.total_sales    = (session.total_sales or 0) + Decimal(str(final))
            session.last_activity_at = utc_now()

        await db.commit()

        # ── إشعارات Telegram للمخزون المنخفض (بعد الـ commit) ─────────────────
        try:
            for p in products_map.values():
                stock = float(p.stock or 0)
                min_stock = float(p.min_stock or 0)
                if stock <= 0:
                    asyncio.create_task(telegram_alerts.alert_out_of_stock(p.name, p.barcode))
                elif stock <= min_stock:
                    asyncio.create_task(telegram_alerts.alert_low_stock(p.name, p.barcode, stock, min_stock))
            # إشعار فاتورة كبيرة
            cashier_name = user.name if hasattr(user, 'name') else str(user.id)
            asyncio.create_task(telegram_alerts.alert_large_invoice(invoice.id, float(invoice.final_total or 0), cashier_name))

            # ── الإرسال التلقائي للفاتورة بناءً على الإعدادات ──
            auto_send = await telegram_alerts.get_system_setting("telegram_auto_send_invoices", "false")
            if auto_send and auto_send.lower() == "true":
                items_summary = "\n".join(
                    f"▫️ {html.escape(entry['product'].name)} ×{float(entry['quantity']):g} = {float(entry['subtotal']):.2f}"
                    for entry in prepared_items
                )
                asyncio.create_task(telegram_alerts.alert_invoice_details(
                    invoice.id, float(invoice.final_total), cashier_name,
                    items_summary, invoice.customer_name
                ))

        except Exception:
            logger.warning("invoice notification failed", exc_info=True)  # لا توقف عملية البيع

    except IntegrityError:
        # طلبان متزامنان بنفس offline_uuid: الثاني يُرجع الفاتورة الأولى بدل خطأ
        await db.rollback()
        duplicate = None
        if data.offline_uuid:
            await db.refresh(user)
            duplicate = (
                await db.execute(
                    select(Invoice)
                    .where(Invoice.offline_uuid == data.offline_uuid)
                    .options(selectinload(Invoice.items).selectinload(InvoiceItem.product), selectinload(Invoice.cashier))
                )
            ).scalar_one_or_none()
        if duplicate is None:
            raise
        svc_ensure_invoice_access(duplicate, user)
        return svc_invoice_to_dict(duplicate)
    except Exception:
        # تفاصيل الأخطاء غير المتوقعة تُسجَّل في RequestContextMiddleware ولا تصل إلى العميل
        await db.rollback()
        raise

    inv = (await db.execute(
        select(Invoice).where(Invoice.id == invoice.id)
        .options(selectinload(Invoice.items).selectinload(InvoiceItem.product))
    )).scalar_one()

    return invoice_to_detail_dict(inv)


@router.get("/{invoice_id}", response_model=InvoiceOut)
async def get_invoice(invoice_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    inv = (await db.execute(
        select(Invoice).where(Invoice.id == invoice_id)
        .options(selectinload(Invoice.items).selectinload(InvoiceItem.product))
    )).scalar_one_or_none()
    if not inv:
        raise HTTPException(404, "الفاتورة غير موجودة")
    svc_ensure_invoice_access(inv, user)
    return invoice_to_detail_dict(inv)


@router.put("/{invoice_id}/pay")
async def mark_invoice_paid(
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    inv = (await db.execute(select(Invoice).where(Invoice.id == invoice_id))).scalar_one_or_none()
    if not inv:
        raise HTTPException(404, "الفاتورة غير موجودة")
    svc_ensure_invoice_access(inv, user)
    if inv.is_cancelled:
        raise HTTPException(409, "الفاتورة ملغاة")
    if not inv.is_paid:
        inv.is_paid = True
        audit_service.record(
            db, user_id=user.id, action="invoice.mark_paid", entity_type="invoice", entity_id=inv.id,
            before={"is_paid": False}, after={"is_paid": True, "final_total": inv.final_total},
        )
    await db.commit()
    return {"ok": True}


@router.post("/{invoice_id}/cancel")
async def cancel_invoice(
    invoice_id: int,
    data: InvoiceCancel,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_manager),
):
    """يلغي الفاتورة ويعيد بضاعتها للمخزون ودفعاتها. مع وجود مرتجع سابق يُستخدم الإرجاع بدل الإلغاء."""
    try:
        claimed = await db.execute(
            update(Invoice)
            .where(Invoice.id == invoice_id, func.coalesce(Invoice.is_cancelled, False) == False)
            .values(is_cancelled=True)
            .execution_options(synchronize_session=False)
        )
        inv = (
            await db.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id)
                .options(
                    selectinload(Invoice.items).selectinload(InvoiceItem.product),
                    selectinload(Invoice.items)
                    .selectinload(InvoiceItem.batch_allocations)
                    .selectinload(InvoiceItemBatchAllocation.batch),
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not inv:
            raise HTTPException(404, "الفاتورة غير موجودة")
        if claimed.rowcount != 1:
            raise HTTPException(409, "الفاتورة ملغاة مسبقًا")
        has_returns = (
            await db.execute(select(InvoiceReturn.id).where(InvoiceReturn.original_invoice_id == inv.id).limit(1))
        ).scalar_one_or_none()
        if has_returns:
            raise HTTPException(409, "على هذه الفاتورة مرتجع سابق، استخدم الإرجاع للبنود المتبقية بدل الإلغاء")

        for item in inv.items:
            await change_product_stock(db, item.product, item.quantity, True)
            movement = {
                "quantity": item.quantity,
                "reference_id": inv.id,
                "reference_type": "invoice",
                "movement_type": "sale_cancel",
                "created_by": user.id,
                "unit_cost": item.product.buy_price,
                "reason": f"إلغاء الفاتورة #{inv.id}: {data.reason}",
            }
            if not await restore_invoice_item_batches(db, invoice_item=item, **movement):
                await create_stock_movement(db, product_id=item.product_id, **movement)

        inv.cancelled_by = user.id
        inv.cancelled_at = utc_now()
        inv.cancel_reason = data.reason
        audit_service.record(
            db, user_id=user.id, action="invoice.cancel", entity_type="invoice", entity_id=inv.id,
            before={"is_cancelled": False, "final_total": inv.final_total, "is_paid": inv.is_paid},
            after={"is_cancelled": True, "reason": data.reason},
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return {"ok": True, "id": invoice_id, "is_cancelled": True}
