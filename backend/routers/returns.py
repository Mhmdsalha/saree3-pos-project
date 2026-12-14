from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from database import get_db
from models import (
    Invoice,
    InvoiceItem,
    InvoiceItemBatchAllocation,
    InvoiceReturn,
    InvoiceReturnItem,
)
from routers.deps import get_current_user
from schemas import ReturnCreate, ReturnOut
from services.inventory_service import (
    change_product_stock,
    create_stock_movement,
    normalize_product_quantity,
    restore_invoice_item_batches,
)
from services import audit_service, store_policy
from services.invoice_service import ensure_invoice_access, q2, q3
from services.timezone_service import local_iso, utc_now

router = APIRouter(prefix="/returns", tags=["returns"])


async def _load_invoice(db: AsyncSession, invoice_id: int):
    return (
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


async def _returned_quantities(db: AsyncSession, invoice_id: int) -> dict[int, Decimal]:
    rows = (
        await db.execute(
            select(InvoiceReturnItem.invoice_item_id, func.sum(InvoiceReturnItem.quantity))
            .join(InvoiceReturn, InvoiceReturn.id == InvoiceReturnItem.return_id)
            .where(InvoiceReturn.original_invoice_id == invoice_id)
            .group_by(InvoiceReturnItem.invoice_item_id)
        )
    ).all()
    return {item_id: q3(quantity) for item_id, quantity in rows}


@router.post("", response_model=ReturnOut)
async def create_return(data: ReturnCreate, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    if not data.items:
        raise HTTPException(400, "يجب تحديد بند واحد على الأقل")

    # كتابة أولاً لأخذ قفل الفاتورة: مرتجعان متزامنان لنفس البند لا يمرّان معاً من فحص "المتبقي"
    await db.execute(
        update(Invoice).where(Invoice.id == data.invoice_id).values(is_returned=Invoice.is_returned)
        .execution_options(synchronize_session=False)
    )
    try:
        invoice = await _load_invoice(db, data.invoice_id)
        if not invoice:
            raise HTTPException(404, "الفاتورة غير موجودة")
        ensure_invoice_access(invoice, user)
        if invoice.is_cancelled:
            raise HTTPException(400, "لا يمكن إرجاع فاتورة ملغاة")
        ret_id = await _apply_return(db, invoice, data, user)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await _return_to_dict(db, ret_id)


async def _apply_return(db: AsyncSession, invoice: Invoice, data: ReturnCreate, user) -> int:
    is_manager = user.role in ("admin", "supervisor")
    if not is_manager:
        window = store_policy.return_window_days()
        if invoice.created_at and invoice.created_at < utc_now() - timedelta(days=window):
            raise HTTPException(403, f"انتهت مدة الإرجاع ({window} يوم)، يلزم مشرف أو مدير")

    items_map = {item.id: item for item in invoice.items}
    returned_before = await _returned_quantities(db, invoice.id)
    requested_quantities: dict[int, Decimal] = {}
    for item in data.items:
        requested_quantities[item.invoice_item_id] = (
            requested_quantities.get(item.invoice_item_id, Decimal("0")) + q3(item.quantity)
        )

    # خصم الفاتورة يُوزَّع على البنود: يُعاد للزبون ما دفعه فعلاً، لا سعر الرف
    invoice_total = q2(invoice.total)
    paid_ratio = q2(invoice.final_total) / invoice_total if invoice_total > 0 else Decimal("0")
    refundable = max(Decimal("0"), q2(invoice.final_total) - q2(invoice.returned_amount))

    prepared_items = []
    for invoice_item_id, requested_quantity in requested_quantities.items():
        original = items_map.get(invoice_item_id)
        if not original:
            raise HTTPException(404, f"البند #{invoice_item_id} غير موجود في الفاتورة")
        product = original.product
        if not product:
            raise HTTPException(404, f"المنتج غير موجود: {original.product_id}")

        quantity = normalize_product_quantity(product, requested_quantity, label="كمية الإرجاع")
        if quantity <= 0:
            raise HTTPException(400, "كمية الإرجاع يجب أن تكون أكبر من صفر")
        sold = q3(original.quantity)
        remaining = sold - returned_before.get(invoice_item_id, Decimal("0"))
        if quantity > remaining:
            raise HTTPException(
                400, f"كمية الإرجاع ({float(quantity):g}) أكبر من المتبقي ({float(remaining):g}) للمنتج '{product.name}'",
            )
        prepared_items.append(
            {
                "original_item": original,
                "product": product,
                "quantity": quantity,
                "subtotal": q2(q2(original.subtotal) * quantity / sold * paid_ratio),
            }
        )

    requested_now = {entry["original_item"].id: entry["quantity"] for entry in prepared_items}
    fully_returned = all(
        returned_before.get(item.id, Decimal("0")) + requested_now.get(item.id, Decimal("0")) >= q3(item.quantity)
        for item in invoice.items
    )
    total_refunded = sum((entry["subtotal"] for entry in prepared_items), Decimal("0"))
    # فروق التقريب تُسوّى على آخر بند، ولا يتجاوز مجموع المرتجعات ما دُفع أبداً
    target = refundable if fully_returned else min(total_refunded, refundable)
    prepared_items[-1]["subtotal"] = max(Decimal("0"), prepared_items[-1]["subtotal"] + target - total_refunded)
    total_refunded = target

    threshold = q2(store_policy.return_supervisor_threshold())
    if not is_manager and total_refunded > threshold:
        raise HTTPException(403, f"مرتجع بقيمة أكبر من {float(threshold):g} يلزمه مشرف أو مدير")

    invoice.returned_amount = q2(invoice.returned_amount) + total_refunded
    invoice.is_returned = fully_returned

    ret = InvoiceReturn(
        original_invoice_id=invoice.id,
        cashier_id=user.id,
        total_refunded=total_refunded,
        reason=data.reason,
        refund_method=data.refund_method,
    )
    db.add(ret)
    await db.flush()

    reason = data.reason or f"إرجاع على الفاتورة #{invoice.id}"
    for entry in prepared_items:
        original, product = entry["original_item"], entry["product"]
        db.add(
            InvoiceReturnItem(
                return_id=ret.id,
                invoice_item_id=original.id,
                product_id=product.id,
                quantity=entry["quantity"],
                price=q2(original.price),
                subtotal=entry["subtotal"],
            )
        )
        await change_product_stock(db, product, entry["quantity"], True)
        movement = {
            "quantity": entry["quantity"],
            "reference_id": ret.id,
            "created_by": user.id,
            "unit_cost": product.buy_price,
            "reason": reason,
        }
        if not await restore_invoice_item_batches(db, invoice_item=original, **movement):
            await create_stock_movement(
                db, product_id=product.id, movement_type="sale_return", reference_type="return", **movement
            )

    audit_service.record(
        db, user_id=user.id, action="invoice.return", entity_type="invoice", entity_id=invoice.id,
        after={"return_id": ret.id, "total_refunded": total_refunded, "refund_method": data.refund_method, "reason": data.reason},
    )
    return ret.id


async def _return_to_dict(db: AsyncSession, return_id: int) -> dict:
    ret = (
        await db.execute(
            select(InvoiceReturn)
            .where(InvoiceReturn.id == return_id)
            .options(selectinload(InvoiceReturn.items).selectinload(InvoiceReturnItem.product))
        )
    ).scalar_one()

    return {
        "id": ret.id,
        "original_invoice_id": ret.original_invoice_id,
        "cashier_id": ret.cashier_id,
        "total_refunded": float(ret.total_refunded or 0),
        "reason": ret.reason,
        "refund_method": ret.refund_method,
        "created_at": ret.created_at,
        "items": [
            {
                "id": row.id,
                "product_id": row.product_id,
                "product_name": row.product.name if row.product else None,
                "quantity": float(row.quantity or 0),
                "price": float(row.price or 0),
                "subtotal": float(row.subtotal or 0),
            }
            for row in ret.items
        ],
    }


@router.get("/invoice/{invoice_id}")
async def get_invoice_returns(invoice_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    invoice = (await db.execute(select(Invoice).where(Invoice.id == invoice_id))).scalar_one_or_none()
    if not invoice:
        raise HTTPException(404, "الفاتورة غير موجودة")
    ensure_invoice_access(invoice, user)

    rows = (
        await db.execute(
            select(InvoiceReturn)
            .where(InvoiceReturn.original_invoice_id == invoice_id)
            .options(selectinload(InvoiceReturn.items).selectinload(InvoiceReturnItem.product))
            .order_by(InvoiceReturn.created_at.desc())
        )
    ).scalars().all()

    return [
        {
            "id": row.id,
            "original_invoice_id": row.original_invoice_id,
            "cashier_id": row.cashier_id,
            "total_refunded": float(row.total_refunded or 0),
            "reason": row.reason,
            "refund_method": row.refund_method,
            "created_at": local_iso(row.created_at),
            "items": [
                {
                    "id": item.id,
                    "invoice_item_id": item.invoice_item_id,
                    "product_id": item.product_id,
                    "product_name": item.product.name if item.product else None,
                    "quantity": float(item.quantity or 0),
                    "price": float(item.price or 0),
                    "subtotal": float(item.subtotal or 0),
                }
                for item in row.items
            ],
        }
        for row in rows
    ]
