"""تنفيذ استعلام كتبه نموذج AI، على فرض أنه قد يكون خبيثاً.

الاستعلام يمر بحواجز مستقلة، وسقوط أحدها لا يكشف شيئاً جديداً:
1. ملف القاعدة مفتوح للقراءة فقط على مستوى المحرك، فالكتابة مستحيلة مهما كان النص.
2. أي اسم لجدول أصلي في النص مرفوض؛ المسموح هو الـ views الموثقة في ai/semantic/schema_doc.md.
3. مراقب SQLite يسمح بالأعمدة التي تعرضها الـ views أصلاً وبدوال محددة، ويرفض كل ما عداها.
4. حد للوقت وللذاكرة ولعدد الصفوف.

لا يكفي الحاجز 3 مع فحص "هل القراءة من داخل view": استعلام مثل WITH v_stock AS (SELECT ... FROM users)
يجعل SQLite يبلّغ أن القراءة من داخل v_stock.
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta, datetime
from pathlib import Path

from services.timezone_service import to_local

VIEWS = frozenset({
    "v_sales_lines", "v_invoices", "v_returns", "v_stock", "v_product_daily_sales", "v_daily_sales",
    "v_customer_debts", "v_stock_movements", "v_purchase_lines",
})
FUNCTIONS = frozenset({
    "abs", "ar", "avg", "ceil", "ceiling", "coalesce", "count", "cume_dist", "date", "datetime", "dense_rank",
    "first_value", "floor", "glob", "group_concat", "ifnull", "iif", "instr", "julianday", "lag", "last_value", "lead",
    "length", "like", "local_hour", "lower", "ltrim", "max", "min", "ntile", "nullif", "percent_rank", "rank", "replace", "round",
    "row_number", "rtrim", "sign", "strftime", "substr", "substring", "sum", "time", "total", "trim", "upper",
})
MAX_ROWS = 500
MAX_SQL_CHARS = 6000
TIMEOUT_SECONDS = 8.0
_MAX_VALUE_BYTES = 1_000_000

_TOKEN = re.compile(
    r"""(?P<space>\s+)
      | (?P<comment>--[^\n]*|/\*.*?(?:\*/|\Z))
      | (?P<quoted>'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\])
      | (?P<word>[^\W\d][\w$]*)
      | (?P<other>.)""",
    re.VERBOSE | re.DOTALL,
)
_TASHKEEL = re.compile(r"[ؐ-ًؚ-ٰٟـ]")
_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ؤ": "و", "ة": "ه"})


class QueryError(Exception):
    """سبب الرفض بالإنجليزية لأنه يُعاد إلى النموذج ليصحح؛ لا يحمل أي بيانات من المتجر."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool


def normalize_arabic(value) -> str | None:
    """أحمد = احمد، وقهوة = قهوه، والمشروبات = مشروبات: الناس تكتب الأسماء بأكثر من شكل."""
    if value is None:
        return None
    text = _TASHKEEL.sub("", unicodedata.normalize("NFKC", str(value)))
    words = (word[2:] if word.startswith("ال") and len(word) > 4 else word for word in text.split())
    return " ".join(words).translate(_LETTERS).lower()


def local_hour(value) -> int | None:
    """ساعة المتجر (0-23) لوقت UTC محفوظ. SQLite لا يعرف المناطق الزمنية ولا التوقيت الصيفي."""
    try:
        return to_local(datetime.fromisoformat(value)).hour
    except (TypeError, ValueError):
        return None


def _json_safe(cell):
    if isinstance(cell, bytes) or (isinstance(cell, float) and not math.isfinite(cell)):
        return None
    return cell


def _check_text(sql: str, tables: set[str]) -> None:
    if len(sql) > MAX_SQL_CHARS:
        raise QueryError("The query is too long.")
    words = []
    for match in _TOKEN.finditer(sql):
        kind, token = match.lastgroup, match.group()
        if kind in ("space", "comment"):
            continue
        # SQLite يقبل النص بين علامتي '...' اسماً لجدول أيضاً
        name = token[1:-1].lower() if kind == "quoted" else token.lower()
        words.append(name)
        if kind not in ("quoted", "word"):
            continue
        if name in tables or name.startswith(("sqlite_", "pragma_")):
            raise QueryError(f"The name {name} is not allowed anywhere, not even as an alias. Use only the documented views.")
        if name in ("now", "current_date", "current_time", "current_timestamp"):
            raise QueryError("Use :today, the store's local date, instead of the current UTC time.")
    if not words or words[0] not in ("select", "with"):
        raise QueryError("Only a single SELECT query is allowed.")


def _view_columns(connection: sqlite3.Connection) -> set[tuple[str, str]]:
    """(الجدول، العمود) لكل ما تقرأه الـ views نفسها."""
    allowed: set[tuple[str, str]] = set()

    def record(action, first, second, *_):
        if action == sqlite3.SQLITE_READ:
            allowed.add((first, second))
        return sqlite3.SQLITE_OK

    connection.set_authorizer(record)
    for view in sorted(VIEWS):
        connection.execute(f"SELECT * FROM {view} LIMIT 0")  # noqa: S608
        # COUNT(*) يُبلَّغ عنه كقراءة بلا اسم عمود
        connection.execute(f"SELECT COUNT(*) FROM {view} WHERE 0")  # noqa: S608
    connection.set_authorizer(None)
    return allowed


def _guard(allowed: set[tuple[str, str]]):
    def authorize(action, first, second, database, _source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_OK if (second or "").lower() in FUNCTIONS else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            # بلا اسم قاعدة = جدول مؤقت عرّفه الاستعلام نفسه بـ WITH
            if database is None or first in VIEWS or (first, second) in allowed:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def date_parameters(today: date) -> dict[str, str]:
    """حدود الفترات الشائعة محسوبة هنا، لا يكتبها النموذج: حساب بداية الأسبوع في SQL كان أكثر أخطائه.

    الأسبوع من السبت إلى الجمعة.
    """
    week_start = today - timedelta(days=(today.weekday() - 5) % 7)
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    values = {
        "today": today,
        "yesterday": today - timedelta(days=1),
        "week_start": week_start,
        "last_week_start": week_start - timedelta(days=7),
        "last_week_end": week_start - timedelta(days=1),
        "month_start": month_start,
        "last_month_start": last_month_end.replace(day=1),
        "last_month_end": last_month_end,
        "year_start": today.replace(month=1, day=1),
    }
    return {name: value.isoformat() for name, value in values.items()}


def run_query(database: str | Path, sql: str, today: date) -> QueryResult:
    """ينفّذ استعلام قراءة واحداً. دالة متزامنة: تُستدعى عبر asyncio.to_thread."""
    sql = sql.strip().rstrip(";").strip()
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.execute("PRAGMA query_only = ON")
        tables = {
            name.lower() for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        _check_text(sql, tables)
        connection.create_function("ar", 1, normalize_arabic, deterministic=True)
        connection.create_function("local_hour", 1, local_hour, deterministic=True)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE_BYTES)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.set_authorizer(_guard(_view_columns(connection)))
        deadline = time.monotonic() + TIMEOUT_SECONDS
        connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        try:
            cursor = connection.execute(sql, date_parameters(today))
            rows = cursor.fetchmany(MAX_ROWS + 1)
        except sqlite3.Error as exc:
            if "interrupted" in str(exc):
                raise QueryError("The query took too long. Filter by date or aggregate less.") from exc
            raise QueryError(f"SQLite error: {exc}") from exc
        except (sqlite3.Warning, ValueError) as exc:
            raise QueryError(f"Invalid query: {exc}") from exc
        columns = [item[0] for item in cursor.description or ()]
    if not columns:
        raise QueryError("The query returned no columns.")
    if len(set(columns)) != len(columns):
        raise QueryError("Every output column needs a unique alias.")
    return QueryResult(columns, [[_json_safe(cell) for cell in row] for row in rows[:MAX_ROWS]], len(rows) > MAX_ROWS)
