"""router: /forecast/* — توقع الطلب واقتراح الشراء (للمدير والمشرف)"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.deps import require_manager
from services.replenishment_service import build_replenishment, product_forecast

router = APIRouter(prefix="/forecast", tags=["forecast"])


@router.get("/replenishment")
async def get_replenishment(
    lead_days: int = Query(default=2, ge=0, le=30),
    order_every_days: int = Query(default=7, ge=1, le=30),
    db: AsyncSession = Depends(get_db),
    _=Depends(require_manager),
):
    """ما الذي ينفد قبل وصول الطلبية القادمة، وكم نطلب من كل مورد. لا يطلب شيئاً بنفسه."""
    return await build_replenishment(db, lead_days=lead_days, order_every_days=order_every_days)


@router.get("/products/{product_id}")
async def get_product_forecast(
    product_id: int,
    days: int = Query(default=14, ge=1, le=30),
    db: AsyncSession = Depends(get_db),
    _=Depends(require_manager),
):
    return await product_forecast(db, product_id, days=days)
