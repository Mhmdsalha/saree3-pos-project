"""سجل التدقيق: من غيّر ماذا ومتى.

لا يعمل commit: السطر يُكتب ضمن نفس transaction العملية، فإن فشلت العملية لا يبقى أثر كاذب.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from models import AuditLog
from services.request_context import client_ip_var, request_id_var

_SENSITIVE = {"password", "hashed_password", "token_version", "telegram_chat_id"}
_MAX_JSON = 8000


def _default(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _dump(data: dict[str, Any] | None) -> str | None:
    if not data:
        return None
    clean = {key: value for key, value in data.items() if key not in _SENSITIVE}
    return json.dumps(clean, ensure_ascii=False, default=_default)[:_MAX_JSON]


def snapshot(obj, fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: getattr(obj, field, None) for field in fields}


def changed(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict, dict]:
    keys = [key for key in after if _default_eq(before.get(key), after[key]) is False]
    return {key: before.get(key) for key in keys}, {key: after[key] for key in keys}


def _default_eq(left, right) -> bool:
    if isinstance(left, (int, float, Decimal)) and isinstance(right, (int, float, Decimal)):
        return abs(float(left) - float(right)) < 1e-9
    return left == right


def record(
    db: AsyncSession,
    *,
    user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditLog(
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before_json=_dump(before),
            after_json=_dump(after),
            ip=client_ip_var.get(),
            request_id=request_id_var.get(),
        )
    )
