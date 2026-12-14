"""اسأل بياناتك: سؤال بالعربية -> استعلام يكتبه النموذج -> تنفيذ على هذا الجهاز.

ما يُرسل إلى الخدمة: السؤال، ووصف الـ views، وتاريخ اليوم. نتائج الاستعلام لا تُرسل أبداً.
"""
from __future__ import annotations

import asyncio
import json
import logging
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
from services.ai_settings import PROVIDERS, AiSettings

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 400
_TIMEOUT = httpx.Timeout(45, connect=8)
# الحد المجاني في Groq ثمانية آلاف رمز في الدقيقة، ويُحسب منه ما يُحجز للرد
_MAX_REPLY_TOKENS = 3000
_CACHE_SIZE = 200
_transport: httpx.AsyncBaseTransport | None = None  # تستبدله الاختبارات بخدمة وهمية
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
- answer: one short Arabic sentence that states the result using placeholders from the FIRST row, for example
  "الأكثر مبيعاً: {product_name}، بكمية {qty}." Never write a number or name you were not given. Use "" if one row cannot
  summarize the result.
- explanation: one or two Arabic sentences on how it was calculated: the period, and what is included or excluded.
- columns: every output column in order, with a short Arabic label and its kind: money, quantity, count, percent
  (already multiplied by 100), date or text.

Definitions the owner expects:
- "مبيعات" with no other detail is sales_total from v_daily_sales; "صافي" is net_sales.
- "ربح" is an estimate: SUM(net_qty * (unit_price - current_unit_cost)) where current_unit_cost > 0. Say it is an estimate.
- "أكثر المنتجات مبيعاً" ranks by quantity (net_qty) unless the question is about money.
- "الشهر الماضي" is the previous calendar month; "آخر 30 يوم" includes today.
- "دين" is in v_customer_debts. A period in the future has no data.
"""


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


def _provider_error(response: httpx.Response) -> AssistantError:
    if response.status_code in (401, 403):
        return AssistantError(400, "الخدمة رفضت المفتاح. أدخل مفتاحاً صالحاً من إعداد الخدمة.")
    if response.status_code == 429:
        try:
            seconds = float(response.headers.get("retry-after", ""))
        except ValueError:
            seconds = 0
        wait = "بعد قليل" if not seconds else f"بعد {max(1, round(seconds))} ثانية" if seconds < 90 else f"بعد {round(seconds / 60)} دقيقة"
        return AssistantError(429, f"وصلت إلى الحد المجاني للخدمة. جرّب {wait}، أو استخدم الأسئلة الجاهزة.")
    if response.status_code == 404:
        return AssistantError(502, "النموذج المختار لم يعد متاحاً. غيّره من إعداد الخدمة.")
    # جسم الرد قد يكرر السؤال، فلا يُسجَّل
    logger.warning("خدمة الـ AI أعادت %s", response.status_code)
    return AssistantError(502, "تعذر الحصول على رد من خدمة الذكاء الاصطناعي. جرّب مرة أخرى أو غيّر صياغة السؤال.")


async def _request(settings: AiSettings, method: str, path: str, **kwargs) -> httpx.Response:
    headers = {"Authorization": f"Bearer {settings.api_key}"}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=_transport) as client:
            return await client.request(method, PROVIDERS[settings.provider].base_url + path, headers=headers, **kwargs)
    except httpx.TimeoutException as exc:
        raise AssistantError(504, "تأخر رد الخدمة. جرّب مرة أخرى.") from exc
    except httpx.HTTPError as exc:
        raise AssistantError(503, "لا يمكن الوصول إلى الخدمة. تأكد من الإنترنت. الأسئلة الجاهزة تعمل دونه.") from exc


async def check_settings(settings: AiSettings) -> None:
    """يتأكد من المفتاح والنموذج بطلب قائمة النماذج، وهو لا يستهلك أسئلة."""
    response = await _request(settings, "GET", "/models")
    # Gemini يعيد 400 للمفتاح الخاطئ
    if response.status_code in (400, 401, 403):
        raise AssistantError(400, "المفتاح غير صحيح. انسخه كاملاً من موقع الخدمة.")
    if response.status_code != 200:
        raise _provider_error(response)
    try:
        names = {str(item["id"]).removeprefix("models/") for item in response.json()["data"]}
    except (ValueError, KeyError, TypeError) as exc:
        raise AssistantError(502, "رد الخدمة غير مفهوم. جرّب لاحقاً.") from exc
    if settings.model not in names:
        raise AssistantError(400, f"النموذج {settings.model} غير متاح لهذا المفتاح.")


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
    response = await _request(settings, "POST", "/chat/completions", json={
        "model": settings.model,
        "messages": messages,
        "temperature": 0,
        "max_completion_tokens": _MAX_REPLY_TOKENS,
        "response_format": {
            "type": "json_schema", "json_schema": {"name": "query_plan", "strict": True, "schema": _SCHEMA},
        },
    })
    if response.status_code != 200:
        raise _provider_error(response)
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
    for attempt in (1, 2):
        content, plan, answerable = await _complete(settings, messages)
        if not answerable:
            return Outcome(plan, None, "model")
        try:
            return Outcome(plan, await asyncio.to_thread(run_query, database, plan.sql, today), "model")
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
        return Outcome(ready, await asyncio.to_thread(run_query, database, ready.sql, today), "ready")
    if settings is None:
        raise AssistantError(409, "هذا السؤال يحتاج إلى إعداد الخدمة المجانية أولاً. الأسئلة الجاهزة تعمل دونها.")

    # السؤال نفسه في اليوم نفسه لا يستهلك من الحد مرتين، والأرقام تُقرأ من جديد كل مرة
    cache_key = (settings.provider, settings.model, today, key)
    if cached := _cache.get(cache_key):
        return Outcome(cached, await asyncio.to_thread(run_query, database, cached.sql, today), "model")
    outcome = await _ask_model(settings, database, question, today)
    if outcome.result is not None:
        _cache[cache_key] = outcome.plan
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return outcome
