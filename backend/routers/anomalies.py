"""router: /anomalies — حركات غير معتادة تحتاج مراجعة.

للمدير فقط، لا للمشرف: المشرف يلغي ويخصم، فقد يكون هو موضوع التنبيه ولا يجوز أن يغلقه بنفسه.
"""
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from database import get_db
from models import AnomalyAlert
from routers.deps import require_admin_only
from services import audit_service
from services.anomaly_service import KIND_TITLES, SCANNED_THROUGH_KEY, STATUSES, currency_label, describe, evidence
from services.system_settings_service import get_system_setting_value
from services.timezone_service import local_iso, utc_now

router = APIRouter(prefix="/anomalies", tags=["anomalies"])


class AnomalyReview(BaseModel):
    status: Literal["open", "normal", "confirmed"]
    note: str | None = Field(default=None, max_length=1000)


def _with_names(statement):
    return statement.options(
        selectinload(AnomalyAlert.user), selectinload(AnomalyAlert.product), selectinload(AnomalyAlert.reviewer),
    )


def _to_dict(alert: AnomalyAlert, currency: str) -> dict:
    return {
        "id": alert.id,
        "kind": alert.kind,
        "title": KIND_TITLES[alert.kind],
        "summary": describe(alert.kind, json.loads(alert.facts_json), currency),
        "date": alert.business_date.isoformat(),
        "severity": alert.severity,
        "user_name": alert.user.name if alert.user else None,
        "product_name": alert.product.name if alert.product else None,
        "status": alert.status,
        "note": alert.note,
        "reviewed_by": alert.reviewer.name if alert.reviewer else None,
        "reviewed_at": local_iso(alert.reviewed_at),
    }


async def _load(db: AsyncSession, alert_id: int) -> AnomalyAlert:
    alert = (await db.execute(_with_names(select(AnomalyAlert).where(AnomalyAlert.id == alert_id)))).scalar_one_or_none()
    if not alert:
        raise HTTPException(404, "التنبيه غير موجود")
    return alert


@router.get("")
async def list_anomalies(
    status: Literal["open", "normal", "confirmed"] = "open",
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _=Depends(require_admin_only),
):
    counts = dict((await db.execute(select(AnomalyAlert.status, func.count()).group_by(AnomalyAlert.status))).tuples().all())
    rows = (
        await db.execute(
            _with_names(select(AnomalyAlert).where(AnomalyAlert.status == status))
            .order_by(
                AnomalyAlert.business_date.desc(),
                case({"high": 0, "medium": 1}, value=AnomalyAlert.severity, else_=2), AnomalyAlert.id,
            ).offset((page - 1) * size).limit(size)
        )
    ).scalars().all()
    currency = await currency_label(db)
    return {
        "counts": {name: counts.get(name, 0) for name in STATUSES},
        "total": counts.get(status, 0),
        "page": page,
        "size": size,
        # آخر يوم فُحص؛ null قبل أول فحص
        "scanned_through": await get_system_setting_value(db, SCANNED_THROUGH_KEY),
        "items": [_to_dict(alert, currency) for alert in rows],
    }


@router.get("/{alert_id}/evidence")
async def get_evidence(alert_id: int, db: AsyncSession = Depends(get_db), _=Depends(require_admin_only)):
    return {"items": await evidence(db, await _load(db, alert_id))}


@router.post("/{alert_id}/review")
async def review_anomaly(
    alert_id: int, data: AnomalyReview, db: AsyncSession = Depends(get_db), admin=Depends(require_admin_only),
):
    """normal = له سبب عادي ويدخل في المعتاد، confirmed = مشكلة فعلاً، open = إعادة فتحه."""
    alert = await _load(db, alert_id)
    before = {"status": alert.status, "note": alert.note}
    alert.status = data.status
    alert.note = (data.note or "").strip() or None
    reopened = data.status == "open"
    alert.reviewed_by = None if reopened else admin.id
    alert.reviewed_at = None if reopened else utc_now()
    audit_service.record(
        db, user_id=admin.id, action="anomaly.review", entity_type="anomaly_alert", entity_id=alert.id,
        before=before, after={"status": alert.status, "note": alert.note},
    )
    await db.commit()
    db.expire(alert, ["reviewer"])
    return _to_dict(await _load(db, alert_id), await currency_label(db))
