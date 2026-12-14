"""router: /audit-logs — سجل التدقيق (للمدير فقط)"""
import json

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from database import get_db
from models import AuditLog
from routers.deps import require_admin_only
from services.timezone_service import local_iso

router = APIRouter(prefix="/audit-logs", tags=["audit"])


def _load(value: str | None):
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:  # سطر طويل قُصّ عند الحفظ
        return {"raw": value}


@router.get("")
async def list_audit_logs(
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: int | None = None,
    user_id: int | None = None,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _=Depends(require_admin_only),
):
    conditions = []
    for column, value in (
        (AuditLog.action, action),
        (AuditLog.entity_type, entity_type),
        (AuditLog.entity_id, entity_id),
        (AuditLog.user_id, user_id),
    ):
        if value is not None:
            conditions.append(column == value)

    total = (await db.execute(select(func.count(AuditLog.id)).where(*conditions))).scalar_one()
    rows = (
        await db.execute(
            select(AuditLog)
            .where(*conditions)
            .options(selectinload(AuditLog.user))
            .order_by(AuditLog.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    return {
        "total": total,
        "page": page,
        "size": size,
        "items": [
            {
                "id": row.id,
                "created_at": local_iso(row.created_at),
                "user_id": row.user_id,
                "user_name": row.user.name if row.user else None,
                "action": row.action,
                "entity_type": row.entity_type,
                "entity_id": row.entity_id,
                "before": _load(row.before_json),
                "after": _load(row.after_json),
                "ip": row.ip,
                "request_id": row.request_id,
            }
            for row in rows
        ],
    }
