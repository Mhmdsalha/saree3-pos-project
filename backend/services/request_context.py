"""سياق الطلب: request_id + IP، سجلات JSON منظّمة، headers دفاعية، ومعالجة الأخطاء غير المتوقعة."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
client_ip_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("client_ip", default=None)

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REDACTIONS = (
    (re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"/ws/[A-Za-z0-9:_-]{8,}"), "/ws/[REDACTED]"),
)

logger = logging.getLogger("flowpos.request")


def redact(value: str) -> str:
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        for key in ("method", "path", "status", "duration_ms"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging() -> None:
    """يُستدعى عند الإقلاع فقط (وليس عند الاستيراد) حتى لا يتدخل في pytest."""
    stream = sys.stdout
    if stream is None:  # PyInstaller --noconsole
        return
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    # httpx يطبع الـ URL كاملاً على مستوى INFO، وفيه توكن بوت تيليجرام
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # سجل الوصول الافتراضي يطبع الـ query string ومسار /ws/<token>؛ سجلّنا يغني عنه
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def client_ip_from_scope(scope) -> str:
    """X-Forwarded-For لا يُصدَّق إلا عند TRUST_PROXY_HEADERS=true.

    نأخذ آخر عنوان (الذي أضافه الـ proxy نفسه)، لأن العناوين الأولى يكتبها العميل كما يشاء.
    """
    if os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true":
        forwarded = Headers(scope=scope).get("x-forwarded-for", "")
        hops = [part.strip() for part in forwarded.split(",") if part.strip()]
        if hops:
            return hops[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "object-src 'none'; base-uri 'self'; frame-ancestors 'self'",
}


class RequestContextMiddleware:
    """Pure ASGI (وليس BaseHTTPMiddleware) حتى تصل الـ contextvars إلى الـ endpoints."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get("x-request-id", "")
        if not _REQUEST_ID_RE.fullmatch(request_id):
            request_id = uuid.uuid4().hex[:16]
        rid_token = request_id_var.set(request_id)
        ip_token = client_ip_var.set(client_ip_from_scope(scope))
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_headers(message):
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            logger.exception("unhandled error on %s %s", scope["method"], scope["path"])
            if response_started:
                raise
            # تفاصيل الخطأ في السجلات فقط؛ العميل يحصل على رقم مرجعي
            response = JSONResponse(
                {"detail": f"حدث خطأ غير متوقع. الرقم المرجعي: {request_id}", "request_id": request_id},
                status_code=500,
            )
            await response(scope, receive, send_with_headers)
        finally:
            logger.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            request_id_var.reset(rid_token)
            client_ip_var.reset(ip_token)
