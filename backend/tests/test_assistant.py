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
    assert normalize_arabic("المشروبات الغازية") == normalize_arabic("مشروبات غازيه")


def test_local_hour_follows_daylight_saving(store):
    sql = "SELECT local_hour('2026-12-01 10:30:00') AS winter, local_hour('2026-07-01 10:30:00') AS summer, local_hour('x') AS bad"
    assert run_query(store, sql, TODAY).rows == [[12, 13, None]]


@pytest.mark.parametrize("sql, mistaken", [
    ("SELECT COUNT(*) AS n FROM v_stock WHERE category = 'المشروبات'", True),
    ("SELECT COUNT(*) AS n FROM v_stock WHERE category IN ('مشروبات')", True),
    ("SELECT COUNT(*) AS n FROM v_stock WHERE supplier LIKE '%' || ar('النظافة') || '%'", True),
    ("SELECT COUNT(*) AS n FROM v_stock WHERE ar(category) LIKE '%' || ar('المشروبات') || '%'", False),
    ("SELECT COUNT(*) AS n FROM v_returns", True),
    ("SELECT COUNT(DISTINCT return_id) AS n FROM v_returns", False),
    ("SELECT COUNT(*) AS n FROM v_invoices WHERE payment_method = 'cash'", False),
    ("SELECT SUM(final_total) AS t FROM v_invoices WHERE is_paid = 0", True),
    ("SELECT SUM(net_total) AS t FROM v_invoices WHERE is_paid = 0", False),
    ("SELECT CASE WHEN stock = 0 THEN 'نافد' ELSE 'متوفر' END AS state FROM v_stock", False),
])
def test_queries_that_run_but_mislead_are_sent_back(sql, mistaken):
    assert bool(ai_assistant._likely_mistake(sql)) is mistaken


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
def configured(service, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", f" {KEY} ")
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
    assert request.url == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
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


async def test_rejected_query_is_repaired_at_most_twice(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan("SELECT hashed_password FROM users")
    configured.plan("SELECT COUNT(*) AS n FROM v_stock")
    response = await ask(http, token, "كم منتج عندي؟")
    assert response.json()["rows"] == [[0]]
    assert "not allowed" in json.loads(configured.requests[1].content)["messages"][-1]["content"]

    configured.plan("SELECT hashed_password FROM users")
    configured.plan("DROP VIEW v_stock")
    configured.plan("SELECT * FROM sessions")
    response = await ask(http, token, "أعطني كلمات السر")
    assert response.status_code == 422
    assert not configured.replies


async def test_misleading_query_is_reviewed_once_then_trusted(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan("SELECT COUNT(*) AS n FROM v_returns")
    configured.plan("SELECT COUNT(*) AS n FROM v_returns")
    assert (await ask(http, token, "كم سطر مرتجع عندي؟")).json()["rows"] == [[0]]
    assert "product rows" in json.loads(configured.requests[1].content)["messages"][-1]["content"]


async def test_short_rate_limit_is_waited_out(live, configured, monkeypatch):  # noqa: F811
    http, _, token, _ = live
    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(ai_assistant.asyncio, "sleep", no_sleep)
    configured.replies.append(httpx.Response(429, headers={"retry-after": "12"}))
    configured.plan("SELECT COUNT(*) AS n FROM v_stock")
    assert (await ask(http, token, "كم منتج عندي؟")).status_code == 200
    configured.replies.append(httpx.Response(429, headers={"retry-after": "600"}))
    response = await ask(http, token, "كم منتج ناقص عندي؟")
    assert response.status_code == 429 and "10 دقيقة" in response.json()["detail"]
    assert waits == [12.5]


async def test_question_outside_the_data(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan("", answerable=False)
    body = (await ask(http, token, "كيف الطقس بكرا؟")).json()
    assert (body["answerable"], body["answer"], body["sql"], body["explanation"]) == (False, None, None, "شرح")


@pytest.mark.parametrize("reply, status, words", [
    (httpx.ConnectError("offline"), 503, "الإنترنت"),
    (httpx.ReadTimeout("slow"), 504, "تأخر"),
    (httpx.Response(429, headers={"retry-after": "40"}), 429, "40 ثانية"),
    (httpx.Response(429, headers={"retry-after": "soon"}), 429, "الحد المجاني"),
    (httpx.Response(401), 400, "المفتاح"),
    (httpx.Response(404), 502, "AI_MODEL"),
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
    assert status["provider"] is None
    for question in status["ready_questions"]:
        response = await ask(http, token, question)
        assert (response.status_code, response.json()["source"]) == (200, "ready"), question
    assert service.requests == []
    assert (await ask(http, token, "سؤال مختلف تماماً")).status_code == 409


async def test_key_never_leaves_the_server(live, configured, caplog):  # noqa: F811
    http, maker, token, _ = live
    status = await http.get("/assistant/status", headers=auth(token))
    assert status.json()["provider"] == "Groq"
    configured.replies.append(httpx.Response(401, json={"error": {"message": f"Invalid key {KEY}"}}))
    configured.replies.append(httpx.Response(500, text=f"failed for {KEY}"))
    replies = [await ask(http, token, "كم ربحت السنة الماضية؟") for _ in range(2)]
    configured.plan("SELECT COUNT(*) AS n FROM v_stock")
    replies.append(await ask(http, token, "كم منتج عندي؟"))
    async with maker() as session:
        logs = (await session.execute(select(AuditLog))).scalars().all()
    exposed = [status.text, caplog.text, repr(ai_settings.load()), *(reply.text for reply in replies),
               *(log.after_json or "" for log in logs)]
    assert not any(KEY in text for text in exposed)


def test_provider_comes_from_the_key_that_is_set(monkeypatch):
    assert ai_settings.load() is None
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    assert (ai_settings.load().provider.label, ai_settings.load().model) == ("Google Gemini", "gemini-3.8-flash")
    monkeypatch.setenv("GROQ_API_KEY", "ضع المفتاح هنا")
    assert ai_settings.load().provider.label == "Google Gemini"
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    monkeypatch.setenv("AI_MODEL", "openai/gpt-oss-20b")
    assert (ai_settings.load().provider.label, ai_settings.load().model) == ("Groq", "openai/gpt-oss-20b")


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


RELAY = "https://relay.example.workers.dev"


@pytest.fixture
def relayed(service, monkeypatch):
    monkeypatch.setenv("AI_RELAY_URL", RELAY + "/")
    monkeypatch.setenv("FLOWPOS_INSTALLATION_ID", "install-1234")
    return service


async def test_without_a_key_the_relay_answers_and_sees_no_installation_id(live, relayed):  # noqa: F811
    http, _, token, _ = live
    status = (await http.get("/assistant/status", headers=auth(token))).json()
    assert status["provider"] == ai_settings.RELAY_LABEL
    relayed.plan("SELECT COUNT(*) AS n FROM v_stock", answer="{n}")
    response = await ask(http, token, "كم منتج عندي؟")
    assert response.status_code == 200

    [request] = relayed.requests
    assert request.url == RELAY + "/v1/chat/completions"
    device = request.headers["authorization"].removeprefix("Bearer ")
    assert len(device) == 32 and "install-1234" not in request.content.decode() + device
    assert device == ai_settings.device_id()
    assert json.loads(request.content)["response_format"]["json_schema"]["name"] == "query_plan"


def test_an_own_key_wins_over_the_relay_and_plain_http_is_refused(monkeypatch):
    monkeypatch.setenv("AI_RELAY_URL", RELAY)
    assert ai_settings.load().provider.relay
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    assert ai_settings.load().provider.label == "Groq"
    monkeypatch.delenv("GROQ_API_KEY")
    monkeypatch.setenv("AI_RELAY_URL", "http://relay.example.com")
    assert ai_settings.load() is None
    monkeypatch.setenv("AI_RELAY_URL", "http://127.0.0.1:8787")
    assert ai_settings.load().provider.relay


@pytest.mark.parametrize("reply, status, words", [
    (httpx.Response(429, headers={"x-relay-limit": "device", "retry-after": "7200"}), 429, "لهذا الجهاز"),
    (httpx.Response(429, headers={"x-relay-limit": "global", "retry-after": "7200"}), 429, "لهذا اليوم"),
    (httpx.Response(502, json={"error": "relay_key_rejected"}), 502, "غير متاحة"),
    (httpx.Response(401), 502, "غير متاحة"),
])
async def test_relay_limits_are_explained_to_the_visitor(live, relayed, reply, status, words):  # noqa: F811
    http, _, token, _ = live
    relayed.replies.append(reply)
    response = await ask(http, token, "كم ربحت السنة الماضية؟")
    assert response.status_code == status
    assert words in response.json()["detail"]
    assert ".env" not in response.json()["detail"]
    assert len(relayed.requests) == 1, "a long relay wait is not retried"


async def test_a_name_filter_that_matches_nothing_is_corrected_once(live, configured):  # noqa: F811
    http, maker, token, _ = live
    async with maker() as session:
        product = await make_product(session, name="قهوة عربية", stock=20)
    await sell(http, token, product, 4)
    # الخطأ الذي رآه المستخدم: "قهوة" في الفئة، وهي في اسم المنتج
    configured.plan(
        "SELECT SUM(net_qty) AS qty FROM v_sales_lines WHERE ar(category) LIKE '%' || ar('قهوة') || '%'",
        answer="بعنا {qty}.", columns=[{"name": "qty", "label": "الكمية", "kind": "quantity"}],
    )
    configured.plan(
        "SELECT SUM(net_qty) AS qty FROM v_sales_lines WHERE ar(product_name) LIKE '%' || ar('قهوة') || '%'"
        " OR ar(category) LIKE '%' || ar('قهوة') || '%'",
        answer="بعنا {qty}.", columns=[{"name": "qty", "label": "الكمية", "kind": "quantity"}],
    )
    body = (await ask(http, token, "كم بعنا قهوة؟")).json()
    assert body["answer"] == "بعنا 4."
    assert "matched nothing" in json.loads(configured.requests[1].content)["messages"][-1]["content"]


async def test_when_nothing_matches_the_visitor_sees_no_results_not_unknown_values(live, configured):  # noqa: F811
    http, _, token, _ = live
    for _ in range(2):
        configured.plan(
            "SELECT SUM(net_qty) AS qty, MAX(product_name) AS top FROM v_sales_lines"
            " WHERE ar(product_name) LIKE '%' || ar('زعفران') || '%'",
            answer="بعنا {qty} وأكثرها {top}.",
            columns=[{"name": "qty", "label": "الكمية", "kind": "quantity"}, {"name": "top", "label": "الأكثر", "kind": "text"}],
        )
    body = (await ask(http, token, "كم بعنا زعفران؟")).json()
    assert (body["rows"], body["answer"]) == ([], None)
    assert len(configured.requests) == 2, "corrected once, then the empty answer is accepted"


async def test_a_real_zero_is_an_answer_and_needs_no_correction(live, configured):  # noqa: F811
    http, _, token, _ = live
    configured.plan(
        "SELECT COUNT(DISTINCT invoice_id) AS n FROM v_sales_lines WHERE ar(product_name) LIKE '%' || ar('زعفران') || '%'",
        answer="{n} فاتورة.", columns=[{"name": "n", "label": "الفواتير", "kind": "count"}],
    )
    body = (await ask(http, token, "كم فاتورة فيها زعفران؟")).json()
    assert body["answer"] == "0 فاتورة."
    assert len(configured.requests) == 1


@pytest.mark.parametrize("use_relay", [False, True])
async def test_a_reply_groq_rejects_for_its_shape_is_retried_once(live, service, monkeypatch, use_relay):  # noqa: F811
    http, _, token, _ = live
    monkeypatch.setenv(*(("AI_RELAY_URL", RELAY) if use_relay else ("GROQ_API_KEY", KEY)))
    rejected = {"error": {"message": "Failed to validate JSON", "type": "invalid_request_error", "code": "json_validate_failed"}}
    service.replies.append(httpx.Response(400, json=rejected))
    service.plan("SELECT COUNT(*) AS n FROM v_stock", answer="{n} منتج.", columns=[{"name": "n", "label": "العدد", "kind": "count"}])
    response = await ask(http, token, "كم منتج عندي؟")
    assert (response.status_code, len(service.requests)) == (200, 2)

    service.replies += [httpx.Response(400, json=rejected), httpx.Response(400, json=rejected)]
    assert (await ask(http, token, "كم صنف عندي؟")).status_code == 502
    assert len(service.requests) == 4, "only one retry"


def test_period_dates_are_given_to_queries_so_the_model_need_not_compute_them():
    from services.ai_query import date_parameters

    wednesday = date_parameters(date(2026, 12, 16))
    assert (wednesday["week_start"], wednesday["last_week_start"], wednesday["last_week_end"]) == (
        "2026-12-12", "2026-12-05", "2026-12-11",
    )
    assert (wednesday["month_start"], wednesday["last_month_start"], wednesday["last_month_end"]) == (
        "2026-12-01", "2026-11-01", "2026-11-30",
    )
    saturday = date_parameters(date(2026, 12, 12))
    assert saturday["week_start"] == "2026-12-12"
    assert date_parameters(date(2026, 1, 1))["last_month_start"] == "2025-12-01"


def test_a_query_can_use_the_period_parameters(store):
    result = run_query(store, "SELECT :week_start AS w, :last_month_end AS m, :yesterday AS y", date(2026, 3, 2))
    assert result.rows == [["2026-02-28", "2026-02-28", "2026-03-01"]]
