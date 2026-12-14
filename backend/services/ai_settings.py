"""إعداد خدمة الـ AI: المزوّد والنموذج والمفتاح.

المفتاح في ملف مشفّر بحساب ويندوز، لا في قاعدة البيانات: نسخ القاعدة الاحتياطية تُنقل وتُرسل.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from services.dpapi import protect_bytes, unprotect_bytes

logger = logging.getLogger(__name__)

_FILE_NAME = "ai-settings.secure"


@dataclass(frozen=True)
class Provider:
    label: str
    base_url: str
    default_model: str
    key_url: str


# الاثنان يقدّمان استخداماً مجانياً ويقبلان صيغة chat/completions نفسها
PROVIDERS = {
    "groq": Provider(
        "Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "https://console.groq.com/keys",
    ),
    "gemini": Provider(
        "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.8-flash",
        "https://aistudio.google.com/apikey",
    ),
}


@dataclass(frozen=True)
class AiSettings:
    provider: str
    model: str
    api_key: str

    def __repr__(self) -> str:  # لا يظهر المفتاح في أي سجل أو رسالة خطأ
        return f"AiSettings(provider={self.provider!r}, model={self.model!r})"


def _path() -> Path:
    configured = os.getenv("FLOWPOS_CONFIG_DIR", "").strip()
    return (Path(configured) if configured else Path(__file__).resolve().parent.parent / ".flowpos-config") / _FILE_NAME


def load() -> AiSettings | None:
    try:
        data = json.loads(unprotect_bytes(_path().read_bytes()))
        settings = AiSettings(data["provider"], data["model"], data["api_key"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        # ملف منقول من جهاز آخر أو تالف: يُدخل المفتاح من جديد
        logger.warning("تعذرت قراءة إعداد الـ AI المحفوظ")
        return None
    return settings if settings.provider in PROVIDERS else None


def save(settings: AiSettings) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps({"provider": settings.provider, "model": settings.model, "api_key": settings.api_key}).encode()
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(protect_bytes(raw))
    temporary.replace(path)


def clear() -> None:
    _path().unlink(missing_ok=True)
