import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import HTTPException
from passlib.context import CryptContext

import services.env_loader  # noqa: F401 — يجب أن يسبق قراءة SECRET_KEY
from services.store_policy import access_token_hours, scanner_token_hours

_INSECURE_SECRET_KEYS = {
    "supermarket-pos-secret-2024-change-in-production",
    "change-this-to-a-long-random-secret",  # قيمة .env.example
}


def _load_secret_key() -> str:
    secret = os.getenv("SECRET_KEY", "").strip()
    if not secret:
        raise RuntimeError("المتغير SECRET_KEY مطلوب قبل تشغيل السيرفر.")
    if secret in _INSECURE_SECRET_KEYS:
        raise RuntimeError("لا يجوز استخدام القيمة الافتراضية غير الآمنة في SECRET_KEY.")
    if len(secret) < 32:
        raise RuntimeError("يجب أن يكون SECRET_KEY بطول 32 حرفًا على الأقل.")
    return secret


SECRET_KEY = _load_secret_key()
ALGORITHM = "HS256"
SCOPE_FULL = "full"
SCOPE_SCANNER = "scanner"

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def token_lifetime(scope: str = SCOPE_FULL) -> timedelta:
    return timedelta(hours=scanner_token_hours() if scope == SCOPE_SCANNER else access_token_hours())


def create_access_token(user, scope: str = SCOPE_FULL) -> str:
    """tv يربط التوكن بنسخة حساب المستخدم، وjti يسمح بإبطاله وحده عند تسجيل الخروج."""
    now = datetime.now(timezone.utc)
    claims = {
        "sub": str(user.id),
        "role": user.role,
        "scope": scope,
        "tv": int(user.token_version or 0),
        "jti": secrets.token_hex(16),
        "iat": now,
        "exp": now + token_lifetime(scope),
    }
    return jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)


def verify_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="التوكن غير صالح") from None
