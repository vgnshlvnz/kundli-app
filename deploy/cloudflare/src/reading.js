// POST /api/reading: forwards one birth to the reading service on the model machine and streams back what it
// writes (Server-Sent Events, a few minutes long). The service sits behind a Cloudflare Tunnel hostname that only
// accepts this Worker's Access service token.
//
// The site as a whole is behind Cloudflare Access (one-time PIN). This is the only route that reaches a private
// machine, so the visitor's Access token is checked here again instead of trusting the edge alone.

import { createRemoteJWKSet, jwtVerify } from "jose";

const MAX_BODY = 2000; // bytes; a reading request is about 150

function problem(status, code, message) {
  return Response.json({ detail: { code, message } }, { status, headers: { "Cache-Control": "no-store" } });
}

const keySets = new Map(); // one cached key set per team domain, per isolate

// True when the request carries a valid Access token for this application.
export async function hasAccess(request, env) {
  const token = request.headers.get("Cf-Access-Jwt-Assertion");
  if (!token) return false;
  const issuer = `https://${env.ACCESS_TEAM_DOMAIN}`;
  if (!keySets.has(issuer)) keySets.set(issuer, createRemoteJWKSet(new URL(`${issuer}/cdn-cgi/access/certs`)));
  try {
    await jwtVerify(token, keySets.get(issuer), { issuer, audience: env.ACCESS_AUD });
    return true;
  } catch {
    return false;
  }
}

// `deps` lets the tests replace the token check and the network.
export async function handleReading(request, env, deps = {}) {
  const check = deps.hasAccess ?? hasAccess;
  const send = deps.fetch ?? fetch;
  if (request.method !== "POST") return problem(405, "method_not_allowed", "Use POST.");
  const configured = env.READING_ORIGIN && env.READING_CLIENT_ID && env.READING_CLIENT_SECRET &&
    env.ACCESS_TEAM_DOMAIN && env.ACCESS_AUD;
  if (!configured) return problem(503, "not_configured", "Readings are not set up.");
  if (!(await check(request, env))) return problem(401, "sign_in_required", "Sign in required.");

  const body = await request.text();
  if (body.length > MAX_BODY) return problem(413, "too_large", "Request too large.");

  let upstream;
  try {
    upstream = await send(`${env.READING_ORIGIN.replace(/\/+$/, "")}/reading`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "CF-Access-Client-Id": env.READING_CLIENT_ID,
        "CF-Access-Client-Secret": env.READING_CLIENT_SECRET,
      },
      body,
      redirect: "manual", // an Access login redirect means the service token was refused
      signal: request.signal, // the visitor leaving stops the reading
    });
  } catch {
    return problem(503, "unavailable", "The reading service cannot be reached.");
  }
  const type = upstream.headers.get("Content-Type") ?? "";
  const passThrough = upstream.status === 200 ? type.startsWith("text/event-stream")
    : [422, 429, 503].includes(upstream.status) && type.startsWith("application/json");
  if (!passThrough) return problem(503, "unavailable", "The reading service cannot be reached.");
  return new Response(upstream.body, {
    status: upstream.status,
    headers: { "Content-Type": type, "Cache-Control": "no-store", "X-Accel-Buffering": "no" },
  });
}
