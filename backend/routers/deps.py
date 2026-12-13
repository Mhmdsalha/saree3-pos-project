"""
Shared dependencies for backend routers.
"""

from fastapi import Cookie, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import SCOPE_SCANNER, verify_token
from database import get_db
from models import RevokedToken, User

_COOKIE_NAME = "pos_token"

# توكن الجوال المربوط بالـ QR يقرأ المنتجات فقط؛ لا بيع ولا تقارير ولا بيانات زبائن.
_SCANNER_ALLOWED = (("GET", "/products"), ("GET", "/categories"), ("GET", "/users/me"))


def extract_token(request: Request, cookie_token: str | None = None) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip() or None
    return cookie_token or request.cookies.get(_COOKIE_NAME) or None


async def authenticate_token(db: AsyncSession, token: str) -> tuple[User, dict]:
    """يتحقق من التوقيع والصلاحية والإبطال وحالة الحساب. يُستخدم في HTTP وWebSocket."""
    payload = verify_token(token)
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="التوكن غير صالح") from None

    # populate_existing: اتصال الـ WebSocket يُبقي نفس الـ session مفتوحة لساعات
    user = (
        await db.execute(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="المستخدم غير موجود")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="الحساب موقوف")
    if int(payload.get("tv") or 0) != int(user.token_version or 0):
        raise HTTPException(status_code=401, detail="انتهت الجلسة، سجّل الدخول مجددًا")

    jti = payload.get("jti")
    if jti and (await db.execute(select(RevokedToken.jti).where(RevokedToken.jti == jti))).scalar_one_or_none():
        raise HTTPException(status_code=401, detail="تم تسجيل الخروج من هذه الجلسة")
    return user, payload


def _scanner_may_access(request: Request) -> bool:
    path = request.url.path.rstrip("/")
    return any(
        request.method == method and (path == prefix or path.startswith(prefix + "/"))
        for method, prefix in _SCANNER_ALLOWED
    )


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    cookie_token: str | None = Cookie(default=None, alias=_COOKIE_NAME),
) -> User:
    token = extract_token(request, cookie_token)
    if not token:
        raise HTTPException(status_code=401, detail="يرجى تسجيل الدخول أولًا")

    user, payload = await authenticate_token(db, token)
    if payload.get("scope") == SCOPE_SCANNER and not _scanner_may_access(request):
        raise HTTPException(status_code=403, detail="الجوال المربوط مخصص لمسح المنتجات فقط")
    return user


async def require_manager(user: User = Depends(get_current_user)) -> User:
    if user.role not in ["admin", "supervisor"]:
        raise HTTPException(status_code=403, detail="غير مصرح بهذه العملية")
    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="هذه العملية متاحة للمدير فقط")
    return user


async def require_admin_only(user: User = Depends(get_current_user)) -> User:
    return await require_admin(user)
