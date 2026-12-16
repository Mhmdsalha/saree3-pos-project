import { test } from "node:test";
import assert from "node:assert/strict";
import { handle } from "../src/worker.js";

const DEVICE = "a".repeat(32);

function kv() {
  const store = new Map();
  return { store, get: async (key) => store.get(key) ?? null, put: async (key, value) => void store.set(key, value) };
}

function env(overrides = {}) {
  return { GROQ_API_KEY: "test-key", USAGE: kv(), DEVICE_DAILY_LIMIT: "2", IP_DAILY_LIMIT: "5", GLOBAL_DAILY_LIMIT: "10", ...overrides };
}

const body = (extra = {}) => ({
  model: "whatever",
  messages: [{ role: "system", content: "schema" }, { role: "user", content: "كم بعت؟" }],
  max_completion_tokens: 99_999,
  response_format: { type: "json_schema", json_schema: { name: "query_plan", strict: true, schema: {} } },
  ...extra,
});

const ask = (e, payload = body(), { device = DEVICE, ip = "1.1.1.1", upstream } = {}) =>
  handle(
    new Request("https://relay.test/v1/chat/completions", {
      method: "POST",
      headers: { authorization: `Bearer ${device}`, "cf-connecting-ip": ip },
      body: JSON.stringify(payload),
    }),
    e,
    { upstream: upstream ?? (async () => new Response('{"choices":[]}', { status: 200 })), now: new Date("2026-12-16T22:00:00Z") },
  );

test("forwards with the relay's key, its own model and a capped reply size", async () => {
  let sent;
  const response = await ask(env(), body(), {
    upstream: async (url, init) => {
      sent = { url, init };
      return new Response('{"choices":[]}', { status: 200 });
    },
  });
  assert.equal(response.status, 200);
  assert.equal(sent.init.headers.authorization, "Bearer test-key");
  const forwarded = JSON.parse(sent.init.body);
  assert.equal(forwarded.model, "openai/gpt-oss-120b");
  assert.equal(forwarded.max_completion_tokens, 2000);
});

test("each device has a daily limit and is told when it resets", async () => {
  const e = env();
  assert.equal((await ask(e)).status, 200);
  assert.equal((await ask(e)).status, 200);
  const blocked = await ask(e);
  assert.equal(blocked.status, 429);
  assert.equal(blocked.headers.get("x-relay-limit"), "device");
  assert.equal(blocked.headers.get("retry-after"), String(2 * 3600));
  assert.equal((await ask(e, body(), { device: "b".repeat(32) })).status, 200);
});

test("new device ids from one address still hit the address limit, and all hit the global one", async () => {
  const e = env({ DEVICE_DAILY_LIMIT: "100", IP_DAILY_LIMIT: "3", GLOBAL_DAILY_LIMIT: "4" });
  for (const d of "abc") assert.equal((await ask(e, body(), { device: d.repeat(32) })).status, 200);
  assert.equal((await ask(e, body(), { device: "d".repeat(32) })).headers.get("x-relay-limit"), "ip");
  assert.equal((await ask(e, body(), { device: "d".repeat(32), ip: "2.2.2.2" })).status, 200);
  assert.equal((await ask(e, body(), { device: "e".repeat(32), ip: "3.3.3.3" })).headers.get("x-relay-limit"), "global");
});

test("only the assistant's request shape is accepted", async () => {
  const e = env();
  assert.equal((await ask(e, body({ response_format: undefined }))).status, 400);
  assert.equal((await ask(e, body({ messages: [{ role: "user", content: "hi" }] }))).status, 400);
  assert.equal((await ask(e, body(), { device: "not-a-device" })).status, 401);
  assert.equal(e.USAGE.store.size, 0, "rejected requests use none of the quota");
});

test("a rejected relay key is reported as a relay problem, not passed through", async () => {
  const response = await ask(env(), body(), { upstream: async () => new Response("{}", { status: 401 }) });
  assert.equal(response.status, 502);
});

test("an unconfigured relay says so", async () => {
  assert.equal((await ask(env({ GROQ_API_KEY: "" }))).status, 503);
});

test("requests Groq turns away for its per-minute limit, or never receives, cost the visitor nothing", async () => {
  const e = env();
  const busy = await ask(e, body(), { upstream: async () => new Response("{}", { status: 429, headers: { "retry-after": "7" } }) });
  assert.equal(busy.status, 429);
  assert.equal(busy.headers.get("retry-after"), "7");
  assert.equal(busy.headers.get("x-relay-limit"), null);
  await ask(e, body(), { upstream: async () => { throw new Error("offline"); } });
  assert.equal((await ask(e)).status, 200);
  assert.equal((await ask(e)).status, 200);
  assert.equal((await ask(e)).headers.get("x-relay-limit"), "device");
});

test("when the main model is busy the next one answers, and the visitor is counted once", async () => {
  const e = env();
  const models = [];
  const response = await ask(e, body(), {
    upstream: async (url, init) => {
      const { model } = JSON.parse(init.body);
      models.push(model);
      return new Response("{}", { status: model === "openai/gpt-oss-120b" ? 429 : 200 });
    },
  });
  assert.equal(response.status, 200);
  assert.deepEqual(models, ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]);
  assert.equal(e.USAGE.store.get("d:2026-12-16:" + DEVICE), "1");
});
