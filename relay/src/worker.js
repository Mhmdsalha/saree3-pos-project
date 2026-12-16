// وسيط مجاني بين نسخ "سريع" المثبّتة وGroq.
// مفتاح Groq يبقى هنا (سرّ في Cloudflare) ولا يصل إلى أي جهاز. كل جهاز يُعرَّف ببصمة
// عشوائية يرسلها البرنامج، وله حد يومي، ولكل عنوان IP حد، وللوسيط كله حد يومي يترك
// جزءاً من حصة Groq المجانية لصاحب المشروع.

const UPSTREAM = "https://api.groq.com/openai/v1/chat/completions";
const MAX_BODY_BYTES = 120_000;
const MAX_REPLY_TOKENS = 2_000;
const ROLES = new Set(["system", "user", "assistant"]);

const json = (data, status = 200, headers = {}) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json", ...headers } });

const limitOf = (env, name, fallback) => {
  const value = Number.parseInt(env[name] ?? "", 10);
  return Number.isFinite(value) && value >= 0 ? value : fallback;
};

function secondsUntilUtcMidnight(now) {
  const next = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1);
  return Math.max(1, Math.ceil((next - now.getTime()) / 1000));
}

// يقبل فقط شكل الطلب الذي يرسله مساعد "اسأل بياناتك"، كي لا يصير الوسيط مدخلاً مجانياً لأي استعمال
export function validate(body) {
  if (!body || typeof body !== "object") return "body";
  const { messages, response_format: format } = body;
  if (!Array.isArray(messages) || messages.length < 2 || messages.length > 4) return "messages";
  for (const message of messages) {
    if (!message || !ROLES.has(message.role) || typeof message.content !== "string") return "message";
  }
  if (messages[0].role !== "system") return "system";
  if (format?.type !== "json_schema" || format?.json_schema?.name !== "query_plan") return "format";
  return null;
}

async function count(kv, key) {
  return Number.parseInt((await kv.get(key)) ?? "0", 10) || 0;
}

export async function handle(request, env, { upstream = fetch, now = new Date() } = {}) {
  const url = new URL(request.url);
  if (request.method === "GET" && url.pathname === "/health") {
    return json({ ok: true, configured: Boolean(env.GROQ_API_KEY) });
  }
  if (request.method !== "POST" || url.pathname !== "/v1/chat/completions") {
    return json({ error: "not_found" }, 404);
  }
  if (!env.GROQ_API_KEY || !env.USAGE) return json({ error: "relay_not_configured" }, 503);

  const device = (request.headers.get("authorization") ?? "").replace(/^Bearer\s+/i, "").trim();
  if (!/^[a-f0-9]{32}$/.test(device)) return json({ error: "bad_device" }, 401);

  const raw = await request.text();
  if (raw.length > MAX_BODY_BYTES) return json({ error: "too_large" }, 413);
  let body;
  try {
    body = JSON.parse(raw);
  } catch {
    return json({ error: "bad_json" }, 400);
  }
  const problem = validate(body);
  if (problem) return json({ error: "unsupported_request", field: problem }, 400);

  const day = now.toISOString().slice(0, 10);
  const ip = request.headers.get("cf-connecting-ip") ?? "unknown";
  const counters = [
    ["global", `g:${day}`, limitOf(env, "GLOBAL_DAILY_LIMIT", 70)],
    ["ip", `i:${day}:${ip}`, limitOf(env, "IP_DAILY_LIMIT", 40)],
    ["device", `d:${day}:${device}`, limitOf(env, "DEVICE_DAILY_LIMIT", 20)],
  ];
  const used = await Promise.all(counters.map(([, key]) => count(env.USAGE, key)));
  const reached = counters.findIndex(([, , limit], index) => used[index] >= limit);
  if (reached !== -1) {
    const [scope, , limit] = counters[reached];
    return json({ error: "daily_limit", scope, limit }, 429, {
      "retry-after": String(secondsUntilUtcMidnight(now)),
      "x-relay-limit": scope,
    });
  }
  // يُحسب الطلب قبل إرساله، فلا تتجاوز الطلبات المتزامنة الحد كثيراً
  const record = (delta) =>
    Promise.all(
      counters.map(([, key], index) =>
        env.USAGE.put(key, String(Math.max(0, used[index] + delta)), { expirationTtl: 2 * 86_400 }),
      ),
    );
  await record(1);

  // لكل نموذج عند Groq حد خاص في الدقيقة: إن انشغل الأول جرّبنا التالي بدل أن يفشل السؤال
  const models = (env.MODELS || "openai/gpt-oss-120b,openai/gpt-oss-20b").split(",").map((m) => m.trim()).filter(Boolean);
  let reply;
  for (const model of models) {
    const outgoing = {
      model,
      messages: body.messages,
      temperature: 0,
      max_completion_tokens: Math.min(Number(body.max_completion_tokens) || MAX_REPLY_TOKENS, MAX_REPLY_TOKENS),
      response_format: body.response_format,
    };
    try {
      reply = await upstream(UPSTREAM, {
        method: "POST",
        headers: { authorization: `Bearer ${env.GROQ_API_KEY}`, "content-type": "application/json" },
        body: JSON.stringify(outgoing),
      });
    } catch {
      await record(0);
      return json({ error: "upstream_unreachable" }, 502);
    }
    if (reply.status !== 429) break;
  }
  // حد Groq للدقيقة رفض الطلب قبل أن يستهلك شيئاً: لا يُخصم من حد الزائر
  if (reply.status === 429) await record(0);
  // رفض المفتاح مشكلة في الوسيط لا في جهاز المستخدم
  if (reply.status === 401 || reply.status === 403) return json({ error: "relay_key_rejected" }, 502);
  const headers = { "content-type": reply.headers.get("content-type") ?? "application/json" };
  const retryAfter = reply.headers.get("retry-after");
  if (retryAfter) headers["retry-after"] = retryAfter;
  return new Response(await reply.text(), { status: reply.status, headers });
}

export default {
  fetch: (request, env) => handle(request, env),
};
