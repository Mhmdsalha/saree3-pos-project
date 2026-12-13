"""قواعد العمل القابلة للضبط من البيئة. القيم تُقرأ وقت الاستخدام ليسهل اختبارها وتغييرها."""
from __future__ import annotations

import os


def _number(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def access_token_hours() -> float:
    return max(1.0, _number("ACCESS_TOKEN_HOURS", 12))


def scanner_token_hours() -> float:
    return max(1.0, _number("SCANNER_TOKEN_HOURS", 12))


def cashier_max_discount_percent() -> float:
    """أعلى خصم يمنحه الكاشير دون مشرف. 100 = بلا حد."""
    return min(100.0, max(0.0, _number("CASHIER_MAX_DISCOUNT_PERCENT", 10)))


def return_window_days() -> int:
    """مدة الإرجاع المسموحة للكاشير؛ المشرف والمدير بلا حد."""
    return max(0, int(_number("RETURN_WINDOW_DAYS", 14)))


def return_supervisor_threshold() -> float:
    """مرتجع بقيمة أكبر من هذا يحتاج مشرفاً."""
    return max(0.0, _number("RETURN_SUPERVISOR_THRESHOLD", 200))
