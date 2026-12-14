"""router: /assistant — اسأل بياناتك.

للمدير فقط: الإجابات قد تكشف الأرباح والديون ومبيعات كل كاشير.
"""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.deps import require_admin_only
from services import ai_assistant, ai_settings, audit_service
from services.ai_assistant import MAX_QUESTION_CHARS, AssistantError
from services.ai_plan import fill_answer
from services.ai_query import QueryError
from services.ai_ready_questions import READY_QUESTIONS
from services.anomaly_service import currency_label
from services.timezone_service import local_business_date

router = APIRouter(prefix="/assistant", tags=["assistant"])


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=MAX_QUESTION_CHARS)


class AssistantSettingsUpdate(BaseModel):
    provider: Literal["groq", "gemini"]
    model: str | None = Field(default=None, max_length=100, pattern=r"^[\w./:-]*$")
    # فارغ = إبقاء المفتاح المحفوظ للمزوّد نفسه
    api_key: str | None = Field(default=None, max_length=400, pattern=r"^[\x21-\x7e]*$")


def _status() -> dict:
    current = ai_settings.load()
    return {
        "configured": current is not None,
        "provider": current.provider if current else None,
        "model": current.model if current else None,
        "providers": [
            {"id": key, "label": item.label, "default_model": item.default_model, "key_url": item.key_url}
            for key, item in ai_settings.PROVIDERS.items()
        ],
        "ready_questions": list(READY_QUESTIONS),
    }


@router.get("/status")
async def get_status(_=Depends(require_admin_only)):
    return _status()


@router.put("/settings")
async def update_settings(
    data: AssistantSettingsUpdate, db: AsyncSession = Depends(get_db), admin=Depends(require_admin_only),
):
    current = ai_settings.load()
    api_key = data.api_key or (current.api_key if current and current.provider == data.provider else "")
    if not api_key:
        raise HTTPException(400, "أدخل مفتاح الخدمة.")
    new = ai_settings.AiSettings(data.provider, data.model or ai_settings.PROVIDERS[data.provider].default_model, api_key)
    await db.commit()  # لا نُبقي اتصال القاعدة مشغولاً أثناء انتظار الشبكة
    try:
        await ai_assistant.check_settings(new)
    except AssistantError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    audit_service.record(
        db, user_id=admin.id, action="ai.settings", entity_type="ai_settings",
        before={"provider": current.provider, "model": current.model} if current else None,
        after={"provider": new.provider, "model": new.model, "key_changed": bool(data.api_key)},
    )
    ai_settings.save(new)
    await db.commit()
    return _status()


@router.delete("/settings")
async def delete_settings(db: AsyncSession = Depends(get_db), admin=Depends(require_admin_only)):
    ai_settings.clear()
    audit_service.record(db, user_id=admin.id, action="ai.settings_removed", entity_type="ai_settings")
    await db.commit()
    return _status()


@router.post("/ask")
async def ask(data: AskRequest, db: AsyncSession = Depends(get_db), admin=Depends(require_admin_only)):
    question = " ".join(data.question.split())
    currency = await currency_label(db)
    database = db.get_bind().url.database
    await db.commit()
    try:
        outcome = await ai_assistant.answer(
            question, database=database, today=local_business_date(), settings=ai_settings.load(),
        )
    except AssistantError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except QueryError as exc:  # استعلام محفوظ لم يعد يكتمل، مثل تجاوز الوقت على قاعدة كبيرة
        raise HTTPException(422, "استغرق السؤال وقتاً أطول من المسموح. حدّد فترة أقصر.") from exc

    plan, result = outcome.plan, outcome.result
    audit_service.record(
        db, user_id=admin.id, action="ai.ask", entity_type="ai_question",
        after={"question": question, "sql": plan.sql, "source": outcome.source, "rows": len(result.rows) if result else None},
    )
    await db.commit()
    known = {column.name: column for column in plan.columns}
    return {
        "question": question,
        "source": outcome.source,
        "answerable": result is not None,
        "answer": fill_answer(plan, result.columns, result.rows, currency) if result else None,
        "explanation": plan.explanation,
        "sql": plan.sql if result else None,
        "columns": [
            {"name": name, "label": known[name].label if name in known else name,
             "kind": known[name].kind if name in known else "text"}
            for name in (result.columns if result else [])
        ],
        "rows": result.rows if result else [],
        "truncated": bool(result and result.truncated),
    }
