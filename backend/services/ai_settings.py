"""خدمة الـ AI المجانية ومفتاحها، من بيئة السيرفر (ملف .env).

المفتاح لا يُكتب في الكود: المستودع عام، ومن يأخذ المفتاح يستهلك الحد المجاني باسم صاحبه.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

import services.env_loader  # noqa: F401 — يجب أن يسبق قراءة المفاتيح

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Provider:
    label: str
    base_url: str
    default_model: str
    key_variable: str


# الاثنان يقدّمان استخداماً مجانياً ويقبلان صيغة chat/completions نفسها. الأول الذي له مفتاح هو المستعمل
PROVIDERS = (
    Provider("Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    Provider(
        "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.8-flash", "GEMINI_API_KEY",
    ),
)


@dataclass(frozen=True)
class AiSettings:
    provider: Provider
    model: str
    api_key: str = field(repr=False)  # لا يظهر في أي سجل أو رسالة خطأ


def load() -> AiSettings | None:
    for provider in PROVIDERS:
        key = os.getenv(provider.key_variable, "").strip()
        if not key:
            continue
        if not key.isascii() or any(char.isspace() for char in key):
            logger.warning("قيمة %s ليست مفتاحاً صالحاً", provider.key_variable)
            continue
        return AiSettings(provider, os.getenv("AI_MODEL", "").strip() or provider.default_model, key)
    return None
