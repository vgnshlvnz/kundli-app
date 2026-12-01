// Cloudflare gateway for the Kundli App.
//
// Static files (modules/web/static plus the generated theme.css) are served from
// Workers static assets; wrangler.jsonc sends only /api/* to this script, which
// forwards it to the FastAPI backend running in one container instance.
// The one exception is /api/reading, which goes to the model machine (see reading.js).
//
// Both hostnames are behind Cloudflare Access (one-time PIN), set up in the Zero Trust
// dashboard: see deploy/README.md.
import { Container, getContainer } from "@cloudflare/containers";

import { handleReading } from "./reading.js";

export class KundliApi extends Container {
  defaultPort = 8080; // uvicorn in the Dockerfile
  sleepAfter = "10m"; // stop (and stop billing) after 10 idle minutes
  enableInternet = false; // the backend needs no outbound network
}

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/reading") return handleReading(request, env);
    if (pathname === "/api" || pathname.startsWith("/api/")) {
      return getContainer(env.KUNDLI_API).fetch(request);
    }
    return env.ASSETS.fetch(request);
  },
};
