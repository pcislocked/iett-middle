# Public Usage Policy — `iett-middle` / `iett.pcislocked.net` / `iettapi.pcislocked.net`

- **Effective Date:** 2026-12-21
- **Operator Contact:** [admin@pcislocked.net](mailto:admin@pcislocked.net)
- **Repository:** [github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
- **AI & Developer Discovery Guide:** `https://iettapi.pcislocked.net/llms.txt`
- **Machine-Readable Policy:** `https://iettapi.pcislocked.net/v1/policy`
- **Upstream Proxy & Rate-Limit Notice:** [PROXY_NOTICE.md](./PROXY_NOTICE.md)

---

## 1. Hosted Access Model

Following earlier automated scraping across all 811 Istanbul transit lines, hosted access under `pcislocked.net` is strictly partitioned into two surfaces:

### a) `https://iett.pcislocked.net/v1/*` (PWA-Only, Same-Origin)
Strictly reserved for the official `iett-pwa` web application via same-origin browser requests. Automated clients, scripts, bots, and forged headers targeting this origin are blocked (`403`/`429`).

### b) `https://iettapi.pcislocked.net` (Controlled External Gateway)
- **Public Rate-Limited MCP (`POST /mcp`, Streamable HTTP):**
  11 bounded read-only tools. The default revision is `2025-11-25` (also negotiates `2025-06-18` and `2025-03-26`).
  - **Turkey (TR) keyless limits:** `30` tool calls/min, `15` distinct routes/5m per IP.
  - **International (non-TR, M1 default) keyless limits:** `30` tool calls/min, `15` distinct routes/5m per IP, sharing a `180` tool calls/min global pool.
  - During abusive international spikes, non-TR `/mcp` may temporarily require an `X-API-Key` (M2 emergency switch).
- **Scoped REST API (`GET /v1/*` with `X-API-Key`):**
  Available for respectful, low-volume personal scripts, hobbyist widgets, and small community tools with per-key rate and route quotas. Access is limited to the approved paths and routes for each key. The PWA's Home bundle and Metrobüs summary are outside this scope.
- **Time-Limited Phase 1 Legacy Grace Migration:**
  Selected previously known low-volume community clients may receive a strictly time-bounded migration grace window (signaled via RFC 9745 `Deprecation` and RFC 8594 `Sunset` headers) before transitioning to an `X-API-Key` or self-hosting.
- **Public Discovery Endpoints:**
  `GET /llms.txt`, `GET /v1/policy`, and `GET /` are publicly readable.

External traffic shares a strictly bounded upstream dispatch budget so hosted `iett-pwa` commuters always retain priority.

The open data license remains unchanged. One client repeatedly scanning routes can trigger upstream throttling or IP blocks for everyone sharing the gateway. Free scoped keys let us isolate excessive traffic and keep the service available to riders, independent developers, and community projects. Keep the key on a trusted backend and out of public client code and URLs.

---

## 2. Requesting a Scoped REST API Key (`X-API-Key`)

If you run a respectful, low-volume personal or community transit tool, email [admin@pcislocked.net](mailto:admin@pcislocked.net) privately with:

- Application/tool name and brief description
- Expected request rate (requests/minute)
- Target route codes or stop codes

Do **not** post API keys, private IP addresses, or client credentials in public GitHub issues.

---

## 3. Self-Hosting for Your Own Projects

`iett-middle` is open-source software. If you want to build your own dashboard, continuous monitor, bot, Home Assistant integration, or high-volume transit app:

- Deploy your own instance of `iett-middle` on your own infrastructure.
- Respect Istanbul Metropolitan Municipality (IBB) / IETT upstream services: keep caching enabled, enforce outbound rate limits, and never sweep all routes in tight polling loops.
- Follow the IBB Open Data CC BY 4.0 license attribution requirements: [data.ibb.gov.tr/license](https://data.ibb.gov.tr/license).

---

## 4. Prohibited Behavior

Against hosted instances operated under `pcislocked.net`:

- Bulk route or stop enumeration (e.g. polling dozens/hundreds of routes or sweeping all 811 lines).
- Running tight retry loops on HTTP `403` or `429` responses (always honor `Retry-After` headers and back off immediately).
- Passing `?force=true` or probing blocked internal/bulk endpoints (`/v1/fleet`, `/v1/fleet/refresh`, `/v1/arac/*`, `/v1/traffic/segments`, `/v1/stops/*/arrivals/raw`, `/health`, `/docs`).
- Forging browser/client headers to bypass same-origin controls on `iett.pcislocked.net`.
- Using cloud/serverless workers, headless browsers, or rotated IPs to circumvent rate limits.
- Republishing hosted endpoints as a public proxy backend for third-party apps.

---

## 5. Upstream Operators & Contact

If you represent IETT, Istanbul Metropolitan Municipality (IBB), or a network operator and have questions, rate-limit feedback, or takedown/blocking requests regarding traffic bearing the `iett-middle` User-Agent, please contact:

- **Email:** [admin@pcislocked.net](mailto:admin@pcislocked.net)
- **GitHub Issues:** [github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)

We respond promptly and can adjust outbound rate limits or pause upstream calls immediately upon request.

---

*Attribution: Contains public sector information licensed under CC BY 4.0 ([data.ibb.gov.tr/license](https://data.ibb.gov.tr/license)).*
