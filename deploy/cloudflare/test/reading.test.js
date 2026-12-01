// Tests for the /api/reading route. Run: cd deploy/cloudflare && npm ci && node --test
import assert from "node:assert/strict";
import { test } from "node:test";

import { handleReading, hasAccess } from "../src/reading.js";

const ENV = {
  READING_ORIGIN: "https://reading.example/", READING_CLIENT_ID: "id.access", READING_CLIENT_SECRET: "secret",
  ACCESS_TEAM_DOMAIN: "team.cloudflareaccess.com", ACCESS_AUD: "aud",
};
const BIRTH = JSON.stringify({ date: "1992-03-11", time: "06:14:00", lat: 3.139, lon: 101.6869, tz: "+08:00", place: "KL" });
const post = (body = BIRTH) => new Request("https://kundli.example/api/reading", { method: "POST", body });
const allow = { hasAccess: async () => true };
const code = async (res) => (await res.json()).detail.code;

test("forwards the body with the service token and streams the answer back", async () => {
  let seen;
  const fetch = async (url, init) => {
    seen = { url, init };
    return new Response('event: chunk\ndata: "hi"\n\n', { headers: { "Content-Type": "text/event-stream; charset=utf-8" } });
  };
  const res = await handleReading(post(), ENV, { ...allow, fetch });
  assert.equal(res.status, 200);
  assert.match(res.headers.get("Content-Type"), /^text\/event-stream/);
  assert.equal(res.headers.get("Cache-Control"), "no-store");
  assert.equal(await res.text(), 'event: chunk\ndata: "hi"\n\n');
  assert.equal(seen.url, "https://reading.example/reading");
  assert.equal(seen.init.body, BIRTH);
  assert.equal(seen.init.redirect, "manual");
  assert.equal(seen.init.headers["CF-Access-Client-Id"], "id.access");
  assert.equal(seen.init.headers["CF-Access-Client-Secret"], "secret");
});

test("refuses without a valid Access token, before calling the service", async () => {
  let called = false;
  const fetch = async () => { called = true; return new Response(""); };
  const res = await handleReading(post(), ENV, { hasAccess: async () => false, fetch });
  assert.equal(res.status, 401);
  assert.equal(await code(res), "sign_in_required");
  assert.equal(called, false);
});

test("a request with no Access header is not signed in", async () => {
  assert.equal(await hasAccess(post(), ENV), false);
});

test("a forged Access token is rejected without trusting it", async () => {
  const request = new Request("https://kundli.example/api/reading", {
    method: "POST", body: BIRTH, headers: { "Cf-Access-Jwt-Assertion": "e30.e30.sig" },
  });
  assert.equal(await hasAccess(request, { ...ENV, ACCESS_TEAM_DOMAIN: "invalid.invalid" }), false);
});

test("fails closed when a setting or secret is missing", async () => {
  for (const key of Object.keys(ENV)) {
    const res = await handleReading(post(), { ...ENV, [key]: "" }, allow);
    assert.equal(res.status, 503, key);
    assert.equal(await code(res), "not_configured", key);
  }
});

test("only POST, and only small bodies", async () => {
  const get = await handleReading(new Request("https://kundli.example/api/reading"), ENV, allow);
  assert.equal(get.status, 405);
  const big = await handleReading(post("x".repeat(2001)), ENV, allow);
  assert.equal(big.status, 413);
});

test("busy, model-down and validation answers from the service are passed on", async () => {
  for (const status of [422, 429, 503]) {
    const fetch = async () => Response.json({ detail: { code: "busy" } }, { status });
    const res = await handleReading(post(), ENV, { ...allow, fetch });
    assert.equal(res.status, status);
    assert.equal(await code(res), "busy");
  }
});

test("an unreachable service, an Access redirect or an HTML error become 'unavailable'", async () => {
  const cases = [
    async () => { throw new Error("connect failed"); },
    async () => new Response(null, { status: 302, headers: { Location: "https://team.cloudflareaccess.com/login" } }),
    async () => new Response("<html>403</html>", { status: 403, headers: { "Content-Type": "text/html" } }),
    async () => new Response("<html>ok</html>", { status: 200, headers: { "Content-Type": "text/html" } }),
    async () => new Response("bad gateway", { status: 502 }),
  ];
  for (const fetch of cases) {
    const res = await handleReading(post(), ENV, { ...allow, fetch });
    assert.equal(res.status, 503);
    assert.equal(await code(res), "unavailable");
  }
});
