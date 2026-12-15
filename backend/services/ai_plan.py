"""خطة الإجابة: الاستعلام وكيف تُعرض نتيجته. يكتبها النموذج أو تكون سؤالاً جاهزاً."""
from __future__ import annotations

import re
from dataclasses import dataclass

KINDS = ("money", "quantity", "count", "percent", "date", "text")
_PLACEHOLDER = re.compile(r"\{\s*(\w+)\s*\}")


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    kind: str


@dataclass(frozen=True)
class Plan:
    sql: str
    # جملة بخانات مثل {qty} تُملأ من الصف الأول على هذا الجهاز؛ فلا تخرج أرقام المتجر منه
    answer: str
    explanation: str
    columns: tuple[Column, ...]


def format_value(value, kind: str, currency: str) -> str:
    if value is None:
        return "غير محدد"
    if isinstance(value, (int, float)) and kind != "text":
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
        return {"money": f"{text} {currency}", "percent": f"{text}%"}.get(kind, text)
    return str(value)


def fill_answer(plan: Plan, columns: list[str], rows: list[list], currency: str) -> str | None:
    """None إن لم توجد جملة أو كانت تشير إلى عمود غير موجود."""
    names = _PLACEHOLDER.findall(plan.answer)
    if not plan.answer.strip() or not rows or any(name not in columns for name in names):
        return None
    # جملة بأرقام وبلا خانات هي تخمين من النموذج، فهو لا يرى البيانات
    if not names:
        return None
    kinds = {column.name: column.kind for column in plan.columns}
    first = dict(zip(columns, rows[0], strict=True))
    return _PLACEHOLDER.sub(lambda match: format_value(first[match[1]], kinds.get(match[1], "quantity"), currency), plan.answer)
