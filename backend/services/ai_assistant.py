"""اسأل بياناتك: سؤال بالعربية -> استعلام يكتبه النموذج -> تنفيذ على هذا الجهاز.

ما يُرسل إلى الخدمة: السؤال، ووصف الـ views، وتاريخ اليوم. نتائج الاستعلام لا تُرسل أبداً.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import httpx

from services.ai_plan import KINDS, Column, Plan
from services.ai_query import QueryError, QueryResult, normalize_arabic, run_query
from services.ai_ready_questions import READY_QUESTIONS
from services.ai_settings import AiSettings

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 400
_TIMEOUT = httpx.Timeout(45, connect=8)
# الحد المجاني في Groq ثمانية آلاف رمز في الدقيقة، ويُحسب منه ما يُحجز للرد
_MAX_REPLY_TOKENS = 3000
_CACHE_SIZE = 200
_transport: httpx.AsyncBaseTransport | None = None  # تستبدله الاختبارات بخدمة وهمية
# الانتظار القصير أريح للمدير من رسالة خطأ؛ الأطول منه يعني انتهاء حد اليوم
_MAX_WAIT_SECONDS = 30
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answerable", "sql", "answer", "explanation", "columns"],
    "properties": {
        "answerable": {"type": "boolean"},
        "sql": {"type": "string"},
        "answer": {"type": "string"},
        "explanation": {"type": "string"},
        "columns": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "label", "kind"],
                "properties": {
                    "name": {"type": "string"},
                    "label": {"type": "string"},
                    "kind": {"type": "string", "enum": list(KINDS)},
                },
            },
        },
    },
}

_INSTRUCTIONS = """\
You turn a store owner's question, usually in Arabic (often Palestinian dialect), into one SQLite SELECT over the views below.
You never see the query results. Reply with JSON only, using these fields:
- answerable: false if the views cannot answer the question, or it is not about the store's data. Then sql is "" and
  explanation says in Arabic, in one sentence, what is missing.
- sql: one SELECT, no comments. Every output column has a unique English snake_case alias. Never use a base table name
  (products, invoices, customers, users, categories, suppliers, purchases, sessions...) anywhere, not even as an alias:
  write invoice_count, not invoices. Round money to 2 decimals. Return only the columns that answer the question, names
  instead of IDs, with the most important row first. Use LIMIT 1 only when the question asks for a single item.
- answer: one short sentence in simple standard Arabic that states the result using placeholders from the FIRST row, for example
  "الأكثر مبيعاً: {product_name}، بكمية {qty}." Never write a number or name you were not given. Use "" if one row cannot
  summarize the result.
- explanation: one or two short sentences in simple standard Arabic, for a shop owner: the period in plain words
  ("من السبت إلى الجمعة الماضيين"), and what is included or excluded. Never mention views, columns, parameters or SQL.
- columns: every output column in order, with a short Arabic label and its kind: money, quantity, count, percent
  (already multiplied by 100), date or text.

Definitions the owner expects:
- "مبيعات" is after discount and before returns: sales_total from v_daily_sales, or final_total from v_invoices when the
  question is per cashier, customer or payment method. Use net_sales or net_total only for "صافي" and for unpaid amounts.
- "كاش" and "بطاقة" as money received need is_paid = 1, because an unpaid invoice also has a payment_method.
- "كم مرتجع", "كم فاتورة", "كم إلغاء" and "كم طلبية" count documents, not their product rows.
- "ربح" is an estimate: SUM(net_qty * (unit_price - current_unit_cost)) where current_unit_cost > 0. Say it is an estimate.
- "أكثر المنتجات مبيعاً" ranks by quantity (net_qty) unless the question is about money.
- "الشهر الماضي" is the previous calendar month; "آخر 30 يوم" includes today.
- "زبون" and "زباين" questions (top customers, how many customers) skip walk-in sales: add customer_id IS NOT NULL.
- "زحمة" and "أزحم" mean the number of invoices, from v_invoices.
- "دين" is in v_customer_debts. A period in the future has no data.
"""


_PER_PRODUCT_VIEW = re.compile(r"\b(v_returns|v_sales_lines|v_purchase_lines|v_stock_movements)\b", re.IGNORECASE)
_COUNT_ROWS = re.compile(r"\bcount\s*\(\s*\*\s*\)", re.IGNORECASE)
_PLAIN_ARABIC_MATCH = re.compile(r"(?:=|<>|!=|\bin\s*\(|\blike)\s*'[^']*[\u0621-\u064a]", re.IGNORECASE)

# عمود بلا ar() مقابل نص موحّد الكتابة
_ONE_SIDED_MATCH = re.compile(r"\w\s*(?:=|\blike)\s*(?:'%'\s*\|\|\s*)?ar\s*\(", re.IGNORECASE)
_UNPAID = re.compile(r"\bis_paid\s*=\s*0", re.IGNORECASE)
# فلتر باسم: عمود نصي موحّد بـ ar() ثم LIKE
_NAME_FILTER = re.compile(r"\bar\s*\(\s*[\w.]+\s*\)\s*like", re.IGNORECASE)
_NOTHING_MATCHED = (
    "The query ran but matched nothing. Check the name filter: a kind of product (coffee, rice, milk) is usually a word "
    "in product_name, while category holds broad groups. Match (ar(product_name) LIKE ... OR ar(category) LIKE ...). "
    "If nothing really matches in that period, reply with the same JSON."
)


def found_nothing(result: QueryResult) -> bool:
    """لا صفوف، أو صفوف كلها فارغة: SUM على لا شيء يعطي صفاً واحداً من NULL."""
    return all(value is None for row in result.rows for value in row)


def _without_empty_rows(result: QueryResult) -> QueryResult:
    # صف من NULL ليس إجابة: يظهر للمستخدم "لا توجد نتائج" بدل "غير محدد"
    return QueryResult(result.columns, [], result.truncated) if result.rows and found_nothing(result) else result


def _likely_mistake(sql: str) -> str | None:
    """أخطاء تنفّذ بلا اعتراض وتعطي رقماً خاطئاً يبدو طبيعياً؛ نطلب من النموذج مراجعتها مرة واحدة."""
    if _PLAIN_ARABIC_MATCH.search(sql) or _ONE_SIDED_MATCH.search(sql):
        return "Compare Arabic names with ar() on both sides and LIKE, because the stored spelling may differ."
    if (view := _PER_PRODUCT_VIEW.search(sql)) and _COUNT_ROWS.search(sql):
        return (
            f"COUNT(*) counts the product rows of {view[1]}, not documents. Use COUNT(DISTINCT return_id, invoice_id, purchase_id"
            " or reference_id), whichever fits. If the question really is about product rows, write COUNT(1)."
        )
    if _UNPAID.search(sql) and "final_total" in sql and "net_total" not in sql:
        return "Use net_total for unpaid amounts: the customer does not owe for returned goods."
    return None


class AssistantError(Exception):
    """خطأ يُعرض للمستخدم كما هو."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Outcome:
    plan: Plan
    result: QueryResult | None  # None = السؤال لا تجيب عنه البيانات
    source: str                 # ready أو model


_cache: OrderedDict[tuple, Plan] = OrderedDict()


def _question_key(text: str) -> str:
    return " ".join("".join(char if char.isalnum() else " " for char in normalize_arabic(text)).split())


_READY = {_question_key(question): plan for question, plan in READY_QUESTIONS.items()}


@lru_cache(maxsize=1)
def system_prompt() -> str:
    root = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parent.parent)
    document = (root / "ai" / "semantic" / "schema_doc.md").read_text(encoding="utf-8")
    sections = ["## " + part for part in document.split("\n## ")[1:]]
    wanted = ("## Rules for the model", "## Views", "## Example questions")
    return _INSTRUCTIONS + "\n" + "\n".join(part for part in sections if part.startswith(wanted))


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return 0.0


def _error_code(response: httpx.Response) -> str:
    """رمز الخطأ فقط، لا نص الرد: قد يكرر السؤال."""
    try:
        error = response.json().get("error")
        code = error.get("code") if isinstance(error, dict) else error
        return str(code)[:40] if code else "-"
    except (ValueError, AttributeError):
        return "-"


def _relay_error(response: httpx.Response) -> AssistantError:
    scope = response.headers.get("x-relay-limit")
    if scope == "device":
        return AssistantError(429, "انتهت أسئلة التجربة لهذا الجهاز اليوم، وتتجدد غداً. الأسئلة الجاهزة تعمل دائماً.")
    if scope in ("ip", "global"):
        return AssistantError(429, "انتهت أسئلة التجربة المجانية لهذا اليوم، وتتجدد غداً. الأسئلة الجاهزة تعمل دائماً.")
    if response.status_code == 429:
        return AssistantError(429, "الخدمة مشغولة الآن. جرّب بعد دقيقة، أو استخدم الأسئلة الجاهزة.")
    logger.warning("وسيط الـ AI أعاد %s (%s)", response.status_code, _error_code(response))
    return AssistantError(502, "خدمة الأسئلة المكتوبة غير متاحة الآن. الأسئلة الجاهزة تعمل دونها.")


def _provider_error(response: httpx.Response, settings: AiSettings) -> AssistantError:
    if settings.provider.relay:
        return _relay_error(response)
    if response.status_code in (401, 403):
        return AssistantError(400, "خدمة الذكاء الاصطناعي رفضت المفتاح. تأكد من قيمته في ملف .env على السيرفر. الأسئلة الجاهزة تعمل دونه.")
    if response.status_code == 429:
        seconds = _retry_after(response)
        wait = "بعد قليل" if not seconds else f"بعد {max(1, round(seconds))} ثانية" if seconds < 90 else f"بعد {round(seconds / 60)} دقيقة"
        return AssistantError(429, f"وصلت إلى الحد المجاني للخدمة. جرّب {wait}، أو استخدم الأسئلة الجاهزة.")
    if response.status_code == 404:
        return AssistantError(502, "نموذج الذكاء الاصطناعي لم يعد متاحاً. حدّد غيره في AI_MODEL داخل ملف .env على السيرفر.")
    # جسم الرد قد يكرر السؤال، فلا يُسجَّل
    logger.warning("خدمة الـ AI أعادت %s (%s)", response.status_code, _error_code(response))
    return AssistantError(502, "تعذر الحصول على رد من خدمة الذكاء الاصطناعي. جرّب مرة أخرى أو غيّر صياغة السؤال.")


def _invalid_generation(response: httpx.Response) -> bool:
    """Groq يرفض أحياناً رد النموذج لأنه خالف شكل JSON المطلوب. المحاولة الثانية تنجح غالباً."""
    return response.status_code == 400 and any(
        code in response.text for code in ("json_validate_failed", "failed_generation")
    )


async def _post(settings: AiSettings, body: dict) -> httpx.Response:
    response = await _post_once(settings, body)
    if response.status_code == 429 and 0 < (seconds := _retry_after(response)) <= _MAX_WAIT_SECONDS:
        await asyncio.sleep(seconds + 0.5)
        response = await _post_once(settings, body)
    elif _invalid_generation(response):
        logger.info("رد النموذج خالف شكل JSON؛ إعادة المحاولة مرة")
        response = await _post_once(settings, body)
    return response


async def _post_once(settings: AiSettings, body: dict) -> httpx.Response:
    headers = {"Authorization": f"Bearer {settings.api_key}"}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=_transport) as client:
            return await client.post(settings.provider.base_url + "/chat/completions", headers=headers, json=body)
    except httpx.TimeoutException as exc:
        raise AssistantError(504, "تأخر رد الخدمة. جرّب مرة أخرى.") from exc
    except httpx.HTTPError as exc:
        raise AssistantError(503, "لا يمكن الوصول إلى الخدمة. تأكد من الإنترنت. الأسئلة الجاهزة تعمل دونه.") from exc


def _parse(response: httpx.Response) -> tuple[str, dict]:
    content = response.json()["choices"][0]["message"]["content"]
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    data = json.loads(text)
    if not isinstance(data["answerable"], bool) or not isinstance(data["sql"], str):
        raise ValueError("unexpected types")
    return content, data


def _to_plan(data: dict) -> Plan:
    columns = tuple(
        Column(str(item["name"]), str(item["label"])[:80], item["kind"] if item["kind"] in KINDS else "text")
        for item in data["columns"]
    )
    return Plan(data["sql"].strip(), str(data["answer"])[:500], str(data["explanation"])[:800], columns)


async def _complete(settings: AiSettings, messages: list[dict]) -> tuple[str, Plan, bool]:
    response = await _post(settings, {
        "model": settings.model,
        "messages": messages,
        "temperature": 0,
        "max_completion_tokens": _MAX_REPLY_TOKENS,
        "response_format": {
            "type": "json_schema", "json_schema": {"name": "query_plan", "strict": True, "schema": _SCHEMA},
        },
    })
    if response.status_code != 200:
        raise _provider_error(response, settings)
    try:
        content, data = _parse(response)
        return content, _to_plan(data), data["answerable"]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        logger.warning("رد غير صالح من نموذج الـ AI: %s", type(exc).__name__)
        raise AssistantError(502, "رد النموذج غير مكتمل. جرّب صياغة أبسط للسؤال.") from exc


async def _ask_model(settings: AiSettings, database: str, question: str, today: date) -> Outcome:
    messages = [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": f"Today is {today.isoformat()} ({_WEEKDAYS[today.weekday()]}).\nQuestion: {question}"},
    ]
    # محاولتان للتصحيح: أخطاء SQL تُعاد إلى النموذج مع رسالة الخطأ
    for attempt in (1, 2, 3):
        content, plan, answerable = await _complete(settings, messages)
        if not answerable:
            return Outcome(plan, None, "model")
        try:
            if attempt == 1 and (mistake := _likely_mistake(plan.sql)):
                raise QueryError(mistake)
            result = await asyncio.to_thread(run_query, database, plan.sql, today)
            # نتيجة فارغة مع فلتر بالاسم غالباً فلتر في العمود الخطأ (قهوة في الفئة بدل اسم المنتج)
            if attempt == 1 and found_nothing(result) and _NAME_FILTER.search(plan.sql):
                raise QueryError(_NOTHING_MATCHED)
            return Outcome(plan, _without_empty_rows(result), "model")
        except QueryError as exc:
            logger.info("استعلام مرفوض (محاولة %s): %s", attempt, exc)
            messages += [
                {"role": "assistant", "content": content},
                {"role": "user", "content": f"The query was rejected: {exc}\nReply with the corrected JSON."},
            ]
    raise AssistantError(422, "لم أستطع تحويل السؤال إلى استعلام صحيح. جرّب صياغة أوضح، مع تحديد الفترة والمنتج.")


async def answer(question: str, *, database: str, today: date, settings: AiSettings | None) -> Outcome:
    key = _question_key(question)
    ready = _READY.get(key)
    if ready:
        return Outcome(ready, _without_empty_rows(await asyncio.to_thread(run_query, database, ready.sql, today)), "ready")
    if settings is None:
        raise AssistantError(409, "الأسئلة المكتوبة غير مفعّلة على هذا السيرفر. استخدم الأسئلة الجاهزة.")

    # السؤال نفسه في اليوم نفسه لا يستهلك من الحد مرتين، والأرقام تُقرأ من جديد كل مرة
    cache_key = (settings.provider.label, settings.model, today, key)
    if cached := _cache.get(cache_key):
        return Outcome(cached, _without_empty_rows(await asyncio.to_thread(run_query, database, cached.sql, today)), "model")
    outcome = await _ask_model(settings, database, question, today)
    if outcome.result is not None:
        _cache[cache_key] = outcome.plan
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return outcome
