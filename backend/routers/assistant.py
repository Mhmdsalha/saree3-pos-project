"""router: /assistant — اسأل بياناتك.

للمدير فقط: الإجابات قد تكشف الأرباح والديون ومبيعات كل كاشير.
"""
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


@router.get("/status")
async def get_status(_=Depends(require_admin_only)):
    settings = ai_settings.load()
    return {
        # null = لا مفتاح على السيرفر، فتعمل الأسئلة الجاهزة فقط
        "provider": settings.provider.label if settings else None,
        "ready_questions": list(READY_QUESTIONS),
    }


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
