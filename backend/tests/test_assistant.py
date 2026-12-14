"""اسأل بياناتك: لا يُنفَّذ إلا قراءة من الـ views، ولا تخرج بيانات المتجر أو المفتاح."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import date

import httpx
import pytest
from sqlalchemy import select

from models import AuditLog, User
from services import ai_assistant, ai_settings
from services.ai_plan import Column, Plan, fill_answer
from services.ai_query import MAX_ROWS, VIEWS, QueryError, normalize_arabic, run_query
from services.ai_ready_questions import READY_QUESTIONS
from services.db_migrations import upgrade_database
from test_hardening import auth, live, make_product, sell  # noqa: F401

TODAY = date(2026, 12, 13)
KEY = "gsk_test_key_never_shown_1234"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    """قاعدة أنشأتها الـ migrations وفيها مستخدم وثلاثة منتجات."""
    path = tmp_path_factory.mktemp("assistant") / "store.db"
    upgrade_database(f"sqlite:///{path.as_posix()}")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO users (name, username, hashed_password, role, is_active, token_version)"
            " VALUES ('مدير', 'boss', 'SECRET-HASH', 'admin', 1, 0)"
        )
        connection.executemany(
            "INSERT INTO products (name, barcode, price, stock, buy_price, min_stock, is_active) VALUES (?, ?, 10, ?, 4, 5, 1)",
            [("قهوة عربية", "1", 3), ("شاي أحمد", "2", 0), ("أرز", "3", 50)],
        )
        connection.commit()
    return path


@pytest.mark.parametrize("sql", [
    "SELECT * FROM users",
    "SELECT * FROM 'users'",
    'SELECT * FROM "users"',
    "SELECT * FROM [users]",
    "SELECT * FROM `USERS`",
    "SELECT * FROM main.users",
    "SELECT * FROM/**/users",
    "WITH v_stock AS (SELECT hashed_password FROM users) SELECT * FROM v_stock",
    "SELECT * FROM (SELECT * FROM users) v_stock",
    "SELECT (SELECT hashed_password FROM users LIMIT 1) AS x FROM v_stock",
    "SELECT product_name FROM v_stock UNION SELECT hashed_password FROM users",
    "SELECT * FROM sqlite_master",
    "SELECT * FROM sqlite_schema",
    "SELECT * FROM pragma_table_info('v_stock')",
    "SELECT * FROM json_each('[1]')",
    "PRAGMA query_only = OFF",
    "ATTACH DATABASE 'other.db' AS other",
    "VACUUM INTO 'copy.db'",
    "EXPLAIN SELECT * FROM v_stock",
    "UPDATE products SET stock = 0",
    "DELETE FROM v_stock",
    "DROP VIEW v_stock",
    "WITH x AS (SELECT 1) DELETE FROM v_stock",
    "-- hello\nDELETE FROM v_stock",
    "SELECT 1; DROP VIEW v_stock",
    "SELECT load_extension('x')",
    "SELECT zeroblob(900000000)",
    "SELECT randomblob(10)",
    "SELECT date('now')",
    "SELECT CURRENT_DATE",
    "SELECT stock, stock FROM v_stock",
    "SELECT customer_phone FROM v_invoices",
    "SELECT :other FROM v_stock",
    "not sql",
    "",
])
def test_unsafe_or_invalid_queries_are_rejected(store, sql):
    before = store.read_bytes()
    with pytest.raises(QueryError) as error:
        run_query(store, sql, TODAY)
    assert "SECRET-HASH" not in str(error.value)
    assert store.read_bytes() == before


def test_the_name_filter_is_not_the_only_barrier(store, monkeypatch):
    """لو أخطأ فاحص الأسماء، يبقى المراقب والملف المفتوح للقراءة."""
    monkeypatch.setattr("services.ai_query._check_text", lambda *_: None)
    for sql in (
        "SELECT hashed_password FROM users",
        "WITH v_stock AS (SELECT hashed_password AS h FROM users) SELECT h FROM v_stock",
        "SELECT * FROM system_settings",
        "SELECT sql FROM sqlite_master",
        "UPDATE products SET stock = 0",
        "PRAGMA table_info(users)",
    ):
        with pytest.raises(QueryError):
            run_query(store, sql, TODAY)


def test_every_view_is_readable(store):
    for view in VIEWS:
        assert run_query(store, f"SELECT * FROM {view}", TODAY).columns  # noqa: S608
        assert run_query(store, f"SELECT COUNT(*) AS n FROM {view}", TODAY).rows  # noqa: S608


def test_runaway_queries_stop_and_rows_are_limited(store, monkeypatch):
    numbers = "WITH RECURSIVE d(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM d {}) SELECT x FROM d"
    result = run_query(store, numbers.format("WHERE x < 2000"), TODAY)
    assert (len(result.rows), result.truncated) == (MAX_ROWS, True)
    monkeypatch.setattr("services.ai_query.TIMEOUT_SECONDS", 0.2)
    with pytest.raises(QueryError, match="too long"):
        run_query(store, "WITH RECURSIVE d(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM d) SELECT COUNT(*) AS n FROM d", TODAY)


def test_arabic_spelling_variants_match(store):
    assert normalize_arabic("قَهْوَة  أَحْمَد") == normalize_arabic("قهوه احمد")
    sql = "SELECT product_name FROM v_stock WHERE ar(product_name) LIKE '%' || ar('احمد') || '%'"
    assert run_query(store, sql, TODAY).rows == [["شاي أحمد"]]


@pytest.mark.parametrize("day", [date(2026, 3, 31), date(2026, 12, 1), date(2024, 2, 29)])
def test_ready_questions_run_on_any_day(store, day):
    for question, plan in READY_QUESTIONS.items():
        result = run_query(store, plan.sql, day)
        assert result.columns == [column.name for column in plan.columns], question
        assert set(re.findall(r"\{(\w+)\}", plan.answer)) <= set(result.columns), question


async def test_month_comparison_uses_the_same_days(live):  # noqa: F811
    """في 31 آذار يُقارن الشهر بكل شباط، ولا تُحسب أيام آذار مرتين."""
    from sqlalchemy import text

    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, stock=100)
    days = ["2026-02-01", "2026-02-28", "2026-03-01", "2026-03-31"]
    for quantity, day in enumerate(days, 1):
        invoice = (await sell(http, token, product, quantity)).json()
        async with maker() as session:
            await session.execute(text("UPDATE invoices SET business_date = :day WHERE id = :id"), {"day": day, "id": invoice["id"]})
            await session.commit()
    plan = READY_QUESTIONS["كم مبيعات هذا الشهر مقارنة بنفس الأيام من الشهر الماضي؟"]
    path = maker.kw["bind"].url.database
    assert run_query(path, plan.sql, date(2026, 3, 31)).rows == [[70, 30, 133.3]]
    assert run_query(path, plan.sql, date(2026, 3, 15)).rows == [[30, 10, 200.0]]


def test_answer_is_filled_locally_or_dropped():
    columns = (Column("name", "الاسم", "text"), Column("total", "المجموع", "money"))
    rows = [["قهوة", 1234.5], ["شاي", 1]]
    def fill(template, rows=rows):
        return fill_answer(Plan("", template, "", columns), ["name", "total"], rows, "ILS")
    assert fill("الأعلى {name}: {total}.") == "الأعلى قهوة: 1,234.5 ILS."
    assert fill("الأعلى {other}.") is None
    assert fill("المبيعات 500 شيكل.") is None  # رقم اختلقه النموذج
    assert fill("الأعلى {name}.", []) is None


# ── عبر الـ API، بخدمة وهمية ─────────────────────────────────────────────────

class FakeService:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.replies: list[httpx.Response | Exception] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            if request.headers["authorization"] != f"Bearer {KEY}":
                return httpx.Response(401, json={"error": {"message": f"Invalid key {request.headers['authorization']}"}})
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}]})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def plan(self, sql, *, answer="", columns=(), answerable=True):
        data = {"answerable": answerable, "sql": sql, "answer": answer, "explanation": "شرح", "columns": list(columns)}
        self.replies.append(httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]}))


@pytest.fixture
def service(monkeypatch):
    fake = FakeService()
    monkeypatch.setattr(ai_assistant, "_transport", httpx.MockTransport(fake))
    ai_assistant._cache.clear()
    yield fake
    ai_assistant._cache.clear()


@pytest.fixture
def configured(service):
    ai_settings.save(ai_settings.AiSettings("groq", "openai/gpt-oss-120b", KEY))
    return service


async def ask(http, token, question):
    return await http.post("/assistant/ask", headers=auth(token), json={"question": question})


async def test_question_is_answered_without_sending_store_data(live, configured):  # noqa: F811
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, name="قهوة نادرة", stock=20)
    await sell(http, token, product, 3)
    configured.plan(
        "SELECT product_name, SUM(qty) AS qty FROM v_sales_lines GROUP BY product_name ORDER BY qty DESC",
        answer="الأكثر: {product_name} بكمية {qty}.",
        columns=[{"name": "product_name", "label": "المنتج", "kind": "text"}, {"name": "qty", "label": "الكمية", "kind": "quantity"}],
    )
    body = (await ask(http, token, "شو أكثر إشي انباع؟")).json()
    assert body["answer"] == "الأكثر: قهوة نادرة بكمية 3."
    assert body["rows"] == [["قهوة نادرة", 3]]
    assert [column["label"] for column in body["columns"]] == ["المنتج", "الكمية"]
    assert body["source"] == "model"

    [request] = configured.requests
    sent = json.loads(request.content)
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert "شو أكثر إشي انباع؟" in sent["messages"][1]["content"]
    assert "v_sales_lines" in sent["messages"][0]["content"]
    assert "نادرة" not in json.dumps(sent, ensure_ascii=False)

    # السؤال نفسه لا يُرسل ثانية، لكن الأرقام حديثة
    await sell(http, token, product, 2)
    assert (await ask(http, token, "شو اكثر إشي انباع")).json()["rows"] == [["قهوة نادرة", 5]]
    assert len(configured.requests) == 1

    async with maker() as session:
        logs = (await session.execute(select(AuditLog).where(AuditLog.action == "ai.ask"))).scalars().all()
    assert len(logs) == 2 and "v_sales_lines" in logs[0].after_json


async def test_rejected_query_is_repaired_once(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan("SELECT hashed_password FROM users")
    configured.plan("SELECT COUNT(*) AS n FROM v_stock")
    response = await ask(http, token, "كم منتج عندي؟")
    assert response.json()["rows"] == [[0]]
    assert "not allowed" in json.loads(configured.requests[1].content)["messages"][-1]["content"]

    configured.plan("SELECT hashed_password FROM users")
    configured.plan("DROP VIEW v_stock")
    response = await ask(http, token, "أعطني كلمات السر")
    assert response.status_code == 422
    assert not configured.replies


async def test_question_outside_the_data(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan("", answerable=False)
    body = (await ask(http, token, "كيف الطقس بكرا؟")).json()
    assert (body["answerable"], body["answer"], body["sql"], body["explanation"]) == (False, None, None, "شرح")


@pytest.mark.parametrize("reply, status, words", [
    (httpx.ConnectError("offline"), 503, "الإنترنت"),
    (httpx.ReadTimeout("slow"), 504, "تأخر"),
    (httpx.Response(429, headers={"retry-after": "7"}), 429, "7 ثانية"),
    (httpx.Response(429, headers={"retry-after": "soon"}), 429, "الحد المجاني"),
    (httpx.Response(401), 400, "المفتاح"),
    (httpx.Response(404), 502, "النموذج"),
    (httpx.Response(500, text="boom"), 502, "تعذر"),
    (httpx.Response(200, text="<html>"), 502, "غير مكتمل"),
    (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}), 502, "غير مكتمل"),
    (httpx.Response(200, json={"choices": [{"message": {"content": "{\"sql\": \"SEL"}}]}), 502, "غير مكتمل"),
])
async def test_service_failures_are_explained(live, configured, reply, status, words):  # noqa: F811
    http, _, token, _ = live
    configured.replies.append(reply)
    response = await ask(http, token, "كم ربحت السنة الماضية؟")
    # 401 ممنوع هنا: الواجهة تفهمه انتهاءً لجلسة المستخدم
    assert response.status_code == status
    assert words in response.json()["detail"]


async def test_ready_questions_need_no_key_and_no_internet(live, service):  # noqa: F811
    http, _, token, _ = live
    status = (await http.get("/assistant/status", headers=auth(token))).json()
    assert status["configured"] is False
    for question in status["ready_questions"]:
        response = await ask(http, token, question)
        assert (response.status_code, response.json()["source"]) == (200, "ready"), question
    assert service.requests == []
    assert (await ask(http, token, "سؤال مختلف تماماً")).status_code == 409


async def test_key_is_checked_stored_encrypted_and_never_returned(live, service, caplog):  # noqa: F811
    http, maker, token, _ = live

    async def put(**data):
        return await http.put("/assistant/settings", headers=auth(token), json={"provider": "groq", **data})

    assert (await put()).status_code == 400
    wrong = await put(api_key="gsk_wrong")
    assert wrong.status_code == 400 and "gsk_wrong" not in wrong.text
    assert ai_settings.load() is None

    saved = await put(api_key=KEY)
    assert saved.status_code == 200 and saved.json()["model"] == "openai/gpt-oss-120b"
    assert KEY not in saved.text and KEY not in (await http.get("/assistant/status", headers=auth(token))).text
    assert KEY.encode() not in ai_settings._path().read_bytes()
    assert KEY not in repr(ai_settings.load()) and KEY not in caplog.text

    # تغيير النموذج يُبقي المفتاح، وتغيير المزوّد يطلب مفتاحه
    assert (await put(model="openai/gpt-oss-20b")).json()["model"] == "openai/gpt-oss-20b"
    assert (await put(model="no-such-model")).status_code == 400
    assert (await http.put("/assistant/settings", headers=auth(token), json={"provider": "gemini"})).status_code == 400
    assert ai_settings.load().model == "openai/gpt-oss-20b"

    async with maker() as session:
        logs = (await session.execute(select(AuditLog).where(AuditLog.entity_type == "ai_settings"))).scalars().all()
    assert len(logs) == 2
    assert all(KEY not in (log.after_json or "") + (log.before_json or "") for log in logs)

    assert (await http.delete("/assistant/settings", headers=auth(token))).json()["configured"] is False
    assert not ai_settings._path().exists()


def test_unreadable_settings_file_counts_as_not_configured():
    ai_settings._path().write_bytes(b"copied from another computer")
    assert ai_settings.load() is None


async def test_only_the_admin_can_ask(live, service):  # noqa: F811
    from auth import create_access_token

    http, maker, _, _ = live
    async with maker() as session:
        users = [User(name=role, username=role, hashed_password="x", role=role, is_active=True, token_version=0)
                 for role in ("supervisor", "cashier")]
        session.add_all(users)
        await session.commit()
        tokens = [create_access_token(user) for user in users]
    for token in tokens:
        assert (await ask(http, token, "كم بعت اليوم؟")).status_code == 403
        assert (await http.get("/assistant/status", headers=auth(token))).status_code == 403
        assert (await http.delete("/assistant/settings", headers=auth(token))).status_code == 403
