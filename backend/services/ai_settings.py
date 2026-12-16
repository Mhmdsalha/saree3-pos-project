"""خدمة الـ AI المجانية ومفتاحها، من بيئة السيرفر (ملف .env).

المفتاح لا يُكتب في الكود: المستودع عام، ومن يأخذ المفتاح يستهلك الحد المجاني باسم صاحبه.
بلا مفتاح، تستعمل النسخة المثبّتة وسيط المشروع (AI_RELAY_URL، انظر relay/) إن وُجد:
المفتاح هناك، ولكل جهاز حد يومي.
"""
from __future__ import annotations

import hashlib
import logging
import os
from urllib.parse import urlparse
from dataclasses import dataclass, field

import services.env_loader  # noqa: F401 — يجب أن يسبق قراءة المفاتيح

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Provider:
    label: str
    base_url: str
    default_model: str
    key_variable: str
    relay: bool = False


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
    return _relay()


RELAY_LABEL = "Groq عبر وسيط المشروع"


def device_id() -> str:
    """بصمة ثابتة للجهاز لا تكشف رقم التثبيت نفسه (يُستعمل في استعادة حساب المدير)."""
    installation = os.getenv("FLOWPOS_INSTALLATION_ID", "").strip() or "development"
    return hashlib.sha256(f"saree3-ai-relay:{installation}".encode()).hexdigest()[:32]


def _relay() -> AiSettings | None:
    url = os.getenv("AI_RELAY_URL", "").strip().rstrip("/")
    if not url:
        return None
    parsed = urlparse(url)
    local = parsed.hostname in ("127.0.0.1", "localhost")
    if parsed.scheme != "https" and not (local and parsed.scheme == "http"):
        logger.warning("AI_RELAY_URL يجب أن يبدأ بـ https://")
        return None
    # الوسيط يختار النموذج بنفسه
    return AiSettings(Provider(RELAY_LABEL, url + "/v1", "relay", "AI_RELAY_URL", relay=True), "relay", device_id())
