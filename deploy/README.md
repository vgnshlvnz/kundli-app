# Deployment: the gate and the chart reading

The Worker and the container are described in the top-level [README](../README.md#deployment-cloudflare). This file
covers the two parts that live outside the repository's code path:

- **The gate.** Both hostnames are behind Cloudflare Access. A visitor types an email address; if it is on the
  allow-list, Cloudflare emails a 6-digit one-time PIN. This is configured in the Zero Trust dashboard, not here.
- **The reading.** After a chart is cast the page calls `POST /api/reading`. The Worker forwards it through a
  Cloudflare Tunnel to `reading_service.py` on the model machine, which runs `jyotish_agent.py` and streams what it
  prints (about four minutes for a full reading).

```
browser ── Access (PIN) ──▶ Worker ──/api/reading──▶ https://kundli-reading.vgnshlv.nz ──tunnel──▶ 127.0.0.1:8090
                              └─ other /api/* ─▶ container            (Access service token)      reading_service.py
                                                                                                  └▶ jyotish_agent.py ─▶ vLLM :8001
```

## 1. Cloudflare Access (Zero Trust dashboard)

1. **Settings → Authentication → Login methods → Add new → One-time PIN.**
2. **Access → Applications → Add an application → Self-hosted**, name `Kundli`.
   - Public hostnames: `kundli.tamizh-jathagam.app` and `jathagam.tamizh-jathagam.app`, path empty (everything).
   - Session duration: 24 hours. Identity providers: One-time PIN only.
   - Policy `Allowed people`: action **Allow**, include **Emails** → the allow-list.
   - After saving, copy the **Application Audience (AUD) tag** from the application's overview.
3. **Access → Service auth → Create service token**, name `kundli-worker`. Copy the Client ID and Client Secret
   (the secret is shown once).
4. **Access → Applications → Add an application → Self-hosted**, name `Kundli reading origin`.
   - Public hostname: `kundli-reading.vgnshlv.nz`.
   - Policy `Worker only`: action **Service Auth**, include **Service Token** → `kundli-worker`.
5. Put the values into the Worker (`deploy/cloudflare/`):
   - `wrangler.jsonc` → `vars.ACCESS_TEAM_DOMAIN` = `<team>.cloudflareaccess.com` (Settings → Custom Pages shows the
     team domain) and `vars.ACCESS_AUD` = the AUD tag from step 2.
   - `npx wrangler secret put READING_CLIENT_ID` and `npx wrangler secret put READING_CLIENT_SECRET` (step 3).

Until all five values are set, `/api/reading` answers 503 and the page shows "not available"; the chart works.

## 2. Reading service (model machine)

Needs Python 3.12 with `fastapi`, `uvicorn`, `jyotish_engine` importable, and the model served on
`localhost:8001` under the name `astro`.

```sh
mkdir -p ~/dataset/astrology/kundli/reading-service
cp deploy/dgx/reading_service.py ~/dataset/astrology/kundli/reading-service/
sudo cp deploy/dgx/kundli-reading.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now kundli-reading
curl -s localhost:8090/health        # {"status":"ok","model":"astro","running":0,"script":true}
```

Tunnel: add this rule to `/etc/cloudflared/config.yml`, above the final `http_status:404` rule, then route the
hostname and restart:

```yaml
  - hostname: kundli-reading.vgnshlv.nz
    service: http://localhost:8090
```

```sh
cloudflared tunnel route dns spark-llm kundli-reading.vgnshlv.nz
sudo systemctl restart cloudflared
```

Settings are environment variables in the unit file (`KUNDLI_AGENT_SCRIPT`, `KUNDLI_MODEL_API`,
`KUNDLI_MODEL_NAME`, `KUNDLI_READING_MAX_CONCURRENT`, `KUNDLI_READING_TIMEOUT`). At most two readings run at once;
a finished reading is kept for the day in `~/.cache/kundli-reading`, so casting the same chart again is instant.

## 3. Checks

```sh
# on the model machine: the same text as running jyotish_agent.py by hand
curl -N localhost:8090/reading -H 'Content-Type: application/json' \
  -d '{"date":"1992-03-11","time":"06:14:00","lat":3.139,"lon":101.6869,"tz":"+08:00","place":"Kuala Lumpur"}'
# from anywhere: refused without the service token (302 or 403), ok with it
curl -s -o /dev/null -w '%{http_code}\n' https://kundli-reading.vgnshlv.nz/health
curl -s https://kundli-reading.vgnshlv.nz/health -H "CF-Access-Client-Id: $ID" -H "CF-Access-Client-Secret: $SECRET"
# the site: a private window shows Cloudflare's login; /api/health without a session is not served
curl -s -o /dev/null -w '%{http_code}\n' https://kundli.tamizh-jathagam.app/api/health
```
