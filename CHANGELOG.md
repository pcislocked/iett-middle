# Changelog

All notable changes to iett-middle will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.3.1] - 2027-01-01

### Changed
- Reduced the manual route and stop cache refresh entity cooldown from 1 hour to 5 minutes and raised the shared per-IP refresh quota to 3 requests per minute and 20 requests per hour with `Retry-After` headers on all rate-limit responses.
- Increased the internal live-route cardinality cap from 40 to 60 distinct routes per 5 minutes per IP and raised the external and MCP cold upstream sub-budget from 15 to 30 requests per minute while keeping the outbound GCRA governor ceiling intact.
- Refreshed bilingual architecture, endpoint, and outbound rate-limit documentation.

### Fixed
- Removed an obsolete undeclared variable from `.env.example` that prevented startup when copying the template directly to `.env`.
- Disabled implicit `:latest` container tag generation on hyphenated prerelease tags and pinned regression coverage for the verified `<HatKodu>` SOAP WSDL tag.

## [0.5.3] - 2026-12-26

### Added
- Persistent SQLite WAL route cache (`data/routes.db`) with 30-day TTL, unbounded stale fallback during upstream outages, in-memory variant/stop mirrors, and low-rate idle background warming that backs off automatically on upstream rate limits.
- Additive stop-arrival telemetry fields (`amenities.bicycle`, `route_variant`, `is_true_depar`, `prediction_type`, `stop_order`, `data_source`, and `destination_is_directional`) while keeping the Home NDJSON stream payload compact.
- Additive route-vehicle stop-pass fields (`last_stop_passed_at`, `last_stop_passed_age_s`, `last_stop_code`, `last_stop_name`, `last_stop_distance_m`, `next_stop_segment_m`, and `is_true_depar`) computed in a single server clock domain and preserved across fleet merges.
- Opt-in `?envelope=true` degraded-source metadata on stop announcements, full-snapshot freshness fields (`is_full_snapshot`, `age_seconds`, `stale`) on `/v1/fleet/meta`, and `cache_info` metadata plus rate-limited same-origin `POST /v1/{routes,stops}/{id}/cache/refresh` endpoints.
- Single-line JSON `watchdog_incident` stdout events and `"status": "degraded"` reporting on `/health` when upstream incidents are active.

### Changed
- Isolated internal PWA vs. external REST singleflight cache surfaces, bounded in-memory vehicle mirrors with LRU eviction, coalesced background `stops.db` writes, and added exponential backoff to the background stop indexer when `stops.db` is already populated.
- Normalized compact license plate queries and added persistent `vehicles.db` fallback on vehicle search suggestions.

### Fixed
- Renumbered duplicate leading stop sequence rows returned by upstream route definitions so variant stop orders remain strictly `1..N`.
- Added hyphen-toggle door-number retries when resolving missing vehicle plates.
- Separated upstream read timeouts from proxy health penalties in the SOAP router and formatted empty `TimeoutError` messages cleanly in logs.
- Deduplicated same-minute branch departures in MCP `get_route_overview` `total_departures` counts so totals match `frequency_bands`, and switched read-only filesystem SQLite fallback to shared `:memory:` instead of `/tmp`.

## [0.5.2.3] - 2026-12-21

- **Pure ASGI Middleware Stack & Stream Overhead Elimination (`app/main.py`, `app/routers/home.py`):** Replaced all 3 stacked `BaseHTTPMiddleware` layers (`SlowAPIMiddleware` and two `@app.middleware("http")` wrappers) with pure ASGI middleware (`_SafeSlowAPIASGIMiddleware`, `_SecurityAndCacheHeadersMiddleware`, `_InternalApiAccessMiddleware`) and removed redundant per-stop `request.is_disconnected()` polling inside `POST /v1/home/bundle/stream`, eliminating streaming pipe/GIL contention.
- **2D Spatial Grid Nearby Stop Lookup (`app/deps.py`, `app/routers/stops.py`):** Added a pre-indexed `0.005°` (~550m) spatial cell grid over the 15k stop catalog for `get_nearby_stops()` with safe radius bounds (`NaN`/`inf`/large-radius handling) and removed `asyncio.to_thread` dispatch overhead on the warm path (`~23ms` → `<0.05ms` on ARM64).
- **NTCAPI GCRA Burst Governor (`app/services/ntcapi_client.py`, `app/config.py`):** Upgraded internal PWA NTCAPI pacing to a GCRA token bucket (`NTCAPI_BURST_SIZE=8`, external/MCP isolated at `burst=1`), eliminating the `80ms` serial stagger on initial cold Home bursts while preserving average throughput limits.
- **Off-Thread Fleet Prep & Cache Micro-Optimizations (`app/deps.py`, `app/services/fleet_poller.py`, `app/services/cache.py`, `app/services/stop_cache.py`):** Offloaded 7,000-vehicle snapshot serialization and key preparation to `asyncio.to_thread` before atomic dict swap (`update_fleet_async`), cached route-handler signature inspection, removed per-call `SELECT 1;` SQLite health probes, and tuned `MAX_CACHE_SIZE` eviction (`10,000`).

## [0.5.2.1] - 2026-12-21

- **App-Level Stdout Logging (`app/main.py`):** Attached a duplicate-safe `_AppStdoutHandler(sys.stdout)` (`INFO` level) to `logging.getLogger("app")` during `lifespan` startup (detecting any existing console `StreamHandler` subclass while ignoring `FileHandler`/in-memory capture handlers and preserving propagation to `watchdog_handler`), ensuring structured `home_bundle_complete` JSON logs reach `docker logs` and Better Stack.
- **Stream Telemetry CORS Headers (`app/main.py`):** Exposed `X-IETT-Stream`, `X-IETT-Gov-State`, and `X-IETT-Stream-Busy` in REST `CORSMiddleware` `expose_headers` for cross-origin PWA clients.
- **GHCR Dual Semver Tagging (`.github/workflows/docker.yml`):** Published both `:vX.Y.Z(.W)` and `:X.Y.Z(.W)` tags alongside `:latest` so 4-part patch releases (`v0.5.2.1`) and `v`-prefixed pulls resolve consistently.

## [0.5.2] - 2026-12-21

- **Progressive NDJSON Home Stream (`POST /v1/home/bundle/stream`):** Added unbuffered line-by-line streaming (`application/x-ndjson`, `Cache-Control: no-cache, no-store, no-transform`, `X-Accel-Buffering: no`) emitting an immediate `meta` frame followed by slim `stop` (top 4 arrivals) and `route` (upcoming Istanbul departures) frames in completion order, protected by an ASGI-lifecycle-tracked `BUNDLE_MAX_ACTIVE_STREAMS=16` cap (`503 Retry-After: 2`), `16s` hard stream deadline, `BUNDLE_MAX_CONCURRENCY=12`, `240/minute` rate limit, and queued-task cancellation on disconnect. *(Requires `iett-pwa >= v0.5.2` for streaming; `POST /v1/home/bundle` remains available for zero-downtime rollout.)*
- **Full-in-Cache, Slim-on-Wire & Zero-Waste Upstream Warming:**
  - Full canonical stop arrivals, full multi-day schedules, and warm 15k catalog stop details (`fetch_stop_detail_data` RAM fast-path) are cached server-side so follow-up `StopPage` / `RoutePage` clicks hit RAM in ~1–3 ms; `GET /v1/routes/{hat_kodu}/schedule?lite=1` now projects upcoming departures at read time without trimming the cached schedule.
  - Offloaded `bundle_fast` missing plate lookups (`get_bus_location`) and unresolved route names to bounded non-blocking background warmers (with read-time destination repair on `StopPage`), cutting cold-stop synchronous NTCAPI calls from `3` to `1`.
  - Harvested valid Istanbul-bounded live bus positions from `ntcapi_ybs` stop arrivals into `_fleet` (`is_full_snapshot=False`) with `O(M)` incremental indexing, an O(1) `_route_name_cache`, strict timestamp freshness checks resilient to midnight rollovers and `>12h` `FiloDurum_json` outages, and untouched `_fleet_updated_at` so `fleet:stale` watchdog alerts stay accurate.
- **Relaxed Internal NTCAPI Governor & Stream Observability:** Raised internal PWA `ntcapi` defaults (`concurrency 6→12`, `min_interval 0.25s→0.08s`, `max_per_window 90→180/60s`, `max_queue_wait 3.0s→4.0s`) while keeping external/MCP strictly isolated (`2` / `15`), added single-line `home_bundle_complete` and `ntcapi_upstream_block` JSON logs, and exposed rolling 5-minute `ntcapi_governor` and `bundle_stream` counters under `GET /health`.

## [0.5.1.1] - 2026-12-21

- Routed `TrafficClient` (`tkmservices.ibb.gov.tr`) requests through `soap_router.get()` with fast direct-first failover and shared TR proxy-pool fallback (`SOAP_PROXY_URLS`), resolving 15-second timeouts on `GET /v1/traffic/index` and MCP `get_traffic_index` from non-Turkey hosts.

## [0.5.1] - 2026-12-21

- Added the bounded Home bundle (`POST /v1/home/bundle`) with per-stop arrival timestamps, per-item errors and a server clock. Added a Metrobüs summary (`GET /v1/metrobus/summary`) that combines planned departures and notices while keeping partial refreshes out of the shared cache.
- Added three read-only MCP overview tools (`get_route_overview`, `get_stop_overview`, `get_metrobus_overview`), direct PWA links, sibling cancellation on budget timeout, and district-aware stop search. Metrobüs links open the full corridor while individual route links open the route.
- Preserved the optional `route_variant` (`guzergahkodu`) supplied with vehicle positions across partial updates so clients can distinguish short UK trips without carrying stale variants across route/direction changes.
- Documented [request limits, data freshness and recovery](./docs/TRANSIT_API.md) and published the [Privacy Policy](./docs/PRIVACY_POLICY.md) ([English](./docs/PRIVACY_POLICY.en.md)). Updated the sample cache settings to match application defaults; existing environment overrides remain in effect.

## [0.5.0.5] - 2026-12-20

- Restored cold fleet polling, migrated traffic lookups to the updated TKM service and validated responses.
- Applied shared SOAP gateway backoff for throttled requests, bounded `Retry-After` and preserved cancellation.
- Distinguished degraded announcement responses from empty results and improved cache and vehicle data diagnostics.

---

## [0.5.0.4] - 2026-12-20
### Added & Fixed
- **MCP Protocol Version Negotiation (`2025-11-25` Google Gemini Compatibility):** Expanded Streamable HTTP `/mcp` support to revisions `2025-11-25`, `2025-06-18`, and `2025-03-26`, echoing negotiated versions in both `initialize` results and `MCP-Protocol-Version` response headers and gracefully negotiating newer client revisions on `initialize` instead of returning HTTP `400`.
- **MCP Branding, Icons & Read-Only Tool Metadata (`2025-11-25`):** Added `serverInfo` display identity (`title: "İETT Canlı Otobüs"`, `description`, `websiteUrl`, `icons`), served same-origin Sarı Hat brand icons on `/icon.png`, `/icon.svg`, and `/favicon.ico` (with `deploy/api-proxy/nginx.conf` pass-through), and added Turkish display `title` + `readOnlyHint` annotations to all 8 MCP tools.
- **PWA Home/Favorites Rate-Limit & Governor Calibration:** Raised cached PWA inbound ceilings (`default_limits` & `/v1/stops/{dcode}` `1200/min`, `/arrivals`/`/routes`/`/announcements`/`/info`/`/time` `600/min`, `/nearby` `240/min`, `/announcements/global|official` `300/180/min`), bumped internal `ntcapi` governor defaults (`6` concurrent / `0.25s` interval / `90 req / 60s`, keeping external `2` conc / `15 req / 60s` and live-route `/buses` limits unchanged), and raised Watchdog `ntcapi:rate_limit` threshold from `5` to `25` throttles / `300s`.

---

## [0.5.0.3] - 2026-12-20
### Added
- **Public Rate-Limited Streamable HTTP `/mcp` (`2025-06-18`):** Added stateless JSON-RPC `/mcp` endpoint with 8 bounded read-only transit tools (`search_stops`, `get_nearby_stops`, `get_stop_arrivals`, `search_routes`, `get_route_buses`, `get_route_schedule`, `get_announcements`, `get_traffic_index`), `16 KiB` body cap, `Origin` validation + MCP-isolated CORS preflight, M1 international pool limits + single-env M2 kill-switch (`MCP_REQUIRE_API_KEY_FOR_FOREIGN`), privacy-safe telemetry (`ua_family`, `initialize` `clientInfo.name`, pseudonymized `ip_hash`), and `/health` `mcp` counters.
- **Controlled External REST Surface & Startup-Only Private Policy:** Added `EXTERNAL_POLICY_FILE` startup loader (fail-closed for external surface on invalid/missing config without impacting `iett-pwa`), scoped `X-API-Key` authentication with shared REST+MCP principal RPM/route cardinality quotas, time-boxed multi-signal legacy grace migration rules emitting RFC 9745 `Deprecation` + RFC 8594 `Sunset` headers, and canonical endpoint/query blocking (`/v1/fleet`, `/v1/arac/*`, `/v1/health`, `/arrivals/raw`, `/v1/traffic/segments`, `?force=true`).
- **Standalone External Proxy Template & Agentic Discovery:** Added `deploy/api-proxy/nginx.conf` (External-Only Topology B stripping privileged internal headers) plus `GET /llms.txt`, `GET /v1/policy`, informative `GET /`, `external_policy.example.json`, and updated `AGENTS.md` / `PUBLIC_USAGE_POLICY.txt` / `PROXY_NOTICE.md`.

### Changed & Fixed
- **PWA-First Atomic `ntcapi` Dispatch Budget & Unified Governor:** Consolidated `MobiettClient` onto the shared `ntcapi_client` governor, raised staged outbound limits (`4` concurrent / `0.35s` interval / `60 req / 60s`, reserving `<= 2` concurrent and `15 req / 60s` for external traffic), isolated mixed-surface singleflight/Watchdog handling on `ExternalNtcApiBudgetError`, and relaxed CGNAT-safe inbound limits (`600/240/60`, `40` distinct routes / `5m`).
- **Multi-Layer Log Hygiene:** Added production `403`/`429` access log suppression with query-string stripping on Uvicorn access logs, throttled `429` warnings, and removed raw coordinates/free-text search queries from operational logs.

---

## [0.5.0.2] - 2026-12-20
### Security & Rate-Limit Hardening
- **Direct-Only `ntcapi.iett.istanbul` & `iett.istanbul` Rollback:** Reverted TR proxy fallback on `ntcapi_client.py` and `iett_scraper.py`; `SOAP_PROXY_URLS` is strictly reserved for `api.ibb.gov.tr` SOAP requests only.
- **Global Outbound `ntcapi` Governor, Blackhole Circuit Breaker & Telegram Watchdog Alerts:** Enforced single-deadline concurrency (`3`), pacing (`350ms`), rolling-window budget (`45 req / 60s`), bounded response reads (`64 KiB` / `10 MiB`), fast timeouts (`1.5s` connect / `4.0s` total), CAS `401` token invalidation, and automatic `120s` circuit breaker on HTTP `403`/`429` (`Retry-After`) or `3` consecutive connect/body timeouts. Integrated `ntcapi:rate_limit` (`warning`), `ntcapi:cooldown` (`critical`), and `recovered` alerts into `WatchdogMonitor` with `/health` telemetry (`watchdog.ntcapi_governor`).
- **Transparent Contactable User-Agent & `From` Header:** Switched outbound IETT/IBB clients (`ntcapi.iett.istanbul`, `api.ibb.gov.tr`, `iett.istanbul`) to `User-Agent: iett-middle/0.5.0.2 (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)` + `From: admin@pcislocked.net` (overridable via `NTCAPI_USER_AGENT` / `CONTACT_EMAIL`).
- **`slowapi` Endpoint Bucketing & Anti-Enumeration Guard:** Fixed `Limiter(..., key_style="endpoint")` (closing the 811-route per-URL bucket bypass), restricted `CF-Connecting-IP`/`X-Forwarded-For` trust to explicit proxy CIDRs, added empirically calibrated tiered limits, enforced a per-IP `15` distinct routes / `5m` cardinality cap on `/v1/routes/{hat_kodu}/buses`, and required `Sec-Fetch-Site: same-origin` (or same-origin `Referer` for Safari <16.4) in `_is_authorized_pwa_api_request()`.
- **Public Usage Policy:** Added `PUBLIC_USAGE_POLICY.txt` and updated `PROXY_NOTICE.md`.

### Reliability & Resource Bounds
- **Memory & `524` Storm Protection:** Bounded SWR background refresh tasks (`MAX_BG_REFRESH_TASKS=16`, `MAX_CONCURRENT_BG_REFRESH=8`, identity-checked `_inflight` cancellation cleanup, `MAX_CACHE_SIZE=3000`), capped `SoapRouteManager` queue wait (`3.0s`) and failover attempts (`2`), added `uvicorn` `--limit-concurrency 64 --backlog 64 --timeout-keep-alive 5` in `Dockerfile`, and enforced a `12s` end-to-end deadline on `/v1/routes/{hat_kodu}/buses` (`15s` TTL / `90s` stale, `6h` `route_metadata` TTL, `SkipCache([])` on empty outage fallback).
- **Zero-`ntcapi` Warm Nearby & Bounded Arrivals Enrichment:** Served `/v1/stops/nearby` from the warm full local spatial index first (`has_stop_search_index()`) with exact-coordinate `60s` cold-start caching, and capped `/v1/stops/{dcode}/arrivals` plate enrichment fan-out (`arrivals_plate_enrichment_max=2`).

---

## [0.5.0.1] - 2026-12-20
### Security & Access Hardening
- **Internal / PWA-Only API Lockdown:** Removed wildcard `allow_origins=["*"]` default from `CORSMiddleware` (now configurable via `CORS_ALLOW_ORIGINS`, default empty), disabled `/docs`, `/redoc`, and `/openapi.json` in production (`ENABLE_DOCS=false`), and restricted `/v1/*` endpoints to `iett-pwa` clients (`X-IETT-Client: iett-pwa`, rejecting `Sec-Fetch-Mode: navigate` / `Sec-Fetch-Site: cross-site`) with optional shared proxy secret (`INTERNAL_API_TOKEN`).
- **Dynamic Better Stack Health IP Allowlist:** Added continuous background refresh of `https://incidents.betterstack.com/ips-by-cluster.json` (`app/services/betterstack_ips.py`) so `/health`, `/healthz`, and `/v1/health` remain accessible and rate-limit-exempt for Better Stack Uptime probes and private/internal IPs while rejecting unauthorized public IPs with `403`.

### Reliability & Upstream Recovery
- **Adaptive TR Proxy Fallback for `ntcapi.iett.istanbul` & `iett.istanbul`:** Wired shared direct-first + multi-proxy fallback routing (`SOAP_PROXY_URLS`, sharing per-gateway quotas and failure cooldowns) into `ntcapi_client.py` and `iett_scraper.py` so direct datacenter IP bans recover automatically over healthy TR proxy peers.

---

## [0.5.0] - 2026-12-06
### Breaking & Behavioral Changes
- **Arrivals Cache TTL & `?force=true` Cooldown (`#108`):** Raised default `CACHE_TTL_ARRIVALS` from `20`s to `30`s (without downward jitter on arrivals) and introduced `ARRIVALS_FORCE_REFRESH_COOLDOWN=10`s so repeated `?force=true` stop refreshes enforce a per-stop cooldown (`10`s default).
- **Deprecated Unused `GET /v1/arac/fleet/{kapino}` Stub (`#111`):** Marked the unimplemented `501` endpoint `deprecated=True` and hid it from the OpenAPI schema (`include_in_schema=False`); clients should use `GET /v1/arac/fleet/{kapino}/detail`.
- **Opt-In Telegram Watchdog Reporter (`#110`):** Added background health monitoring while keeping `ENABLE_TELEGRAM_REPORTER=false` by default (zero outbound network requests unless explicitly enabled with `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID`).

### Added
- **Turkish-Normalized & Multi-Token Search (`BUG-05`, `#109`):** Added `app/utils/search_normalize.py` (`fold_turkish`, `compact_key`, `tokenize`, `turkish_upper`, `route_query_variants`, and 5-tier `score_match`) with in-memory ranked indexing for `/v1/routes/search` and `/v1/stops/search` plus SQLite `fold_compact` UDF fallback. *(Reported by [@laserbirdx](https://github.com/laserbirdx))*
- **Self-Monitoring Health Watchdog & Redacted Telegram Alerts (`BUG-08`, `#110`):** Added `WatchdogMonitor`, `RingBufferLogHandler`, and `TelegramReporter` monitoring background task health, fleet freshness, and error bursts with cooldowns, recovery alerts, strict secret scrubbing (`[REDACTED]`), in-memory `.zip` diagnostic log bundles, and safe status metadata on `/health`.
- **Per-Stop Cooldown & Force Cache Bypass (`BUG-01a`, `#108`):** Added `?force=true` support on `/v1/stops/{dcode}/arrivals` backed by `cache_force_refresh` (preserving stale fallback if upstream fails).

### Fixed
- **Coalesced Follower Cache Header & ReDoS Hardening (`#108`, `#109`):** Populated `X-IETT-Updated-At` accurately on coalesced follower requests in `cache_get_or_fetch`, and resolved CodeQL ReDoS alerts in search normalization helpers.

### Documentation, Tooling & Dependencies
- **Docs & OpenAPI Audit (`#111`):** Updated `README.md`, `AGENTS.md`, `PROXY_NOTICE.md`, `CHANGELOG.md`, `announcements.py` & `traffic.py` docstrings, and explicitly documented the `X-Arac-Session-Key` header on `/v1/arac/fleet/{kapino}/detail`.
- **Dependencies:** `pyright >= 1.1.414` (`#100`), `ruff >= 0.17.3` (`#101`), `pytest >= 9.2.0` (`#102`), `actions/setup-python` `5 → 7` (`#104`), `actions/checkout` `4 → 7` (`#105`).

### Acknowledgements
- Special thanks to **[@laserbirdx](https://github.com/laserbirdx)** for reporting the Turkish/hyphen/space search normalization issue (`#109`).

---

## [0.4.13] - 2026-11-26
### Fixed
- SOAP vekil geri çekilme (backoff) taşma hatası (`OverflowError`) ve eşzamanlı hız sınırı yarış durumu giderildi
- Upstream hata yakalama, önbellek/SQLite eşzamanlılığı, kısmi filo koruması ve token yenileme kararlılığı iyileştirildi

---

## [0.4.12.6] - 2026-11-16
### Changed
- Bağlantı kararlılığı ve yedek servis iyileştirmeleri

---

## [0.4.12.5] - 2026-11-03
### Changed
- Sürüm senkronizasyonu

---

## [0.4.12.4] - 2026-11-01
### Changed
- Güvenlik ve hız iyileştirmeleri

---

## [0.4.12.3] - 2026-10-29
### Changed
- **Official Announcements Rate Limit Adjusted:** Increased rate limit on `GET /v1/announcements/official` from `20/minute` to `30/minute` to accommodate rapid initial client navigations while maintaining upstream cache protection.

---

## [0.4.12] - 2026-10-28
### Fixed
- **Turkish Characters in Route Codes Support:** Fixed HTTP 422 Unprocessable Entity error when querying routes with Turkish characters (e.g. `15ŞN`, `15KÇ`, `14ŞB`). Expanded route code path parameter regex to `^[A-Za-z0-9ÇĞİÖŞÜçğıöşü_ -]+$` and added locale-aware Turkish casing normalization (`i -> İ`, `ı -> I`) across all route endpoints (`/v1/routes/{hat_kodu}`).

---

## [0.4.11] - 2026-10-26
### Added
- **Persistent SQLite Stop Cache (`data/stops.db`):** Implemented high-performance WAL-mode SQLite storage with thread-safe connection pooling, non-destructive `COALESCE` upserts, and automatic schema migrations for persistent stop cataloging across server restarts.
- **Squid Ingestion Hooks:** Seamlessly intercepts and learns stop metadata across `/v1/stops/search`, `/v1/stops/{stop_code}`, `/v1/routes/{code}/stops`, and `/v1/stops/nearby` without blocking the async event loop (`run_in_executor`).
- **Turkish Case-Insensitive Stop Search:** Normalized dotted and dotless I handling (`i/İ`, `ı/I`) alongside whitespace collapsing in stop name filtering and ranking.
- **Scaled Nearby Stops Querying:** Expanded `GET /v1/stops/nearby` limit up to 1000 stops with bounding-box spatial filtering, true Haversine distance ordering, and directional variant code filtering.

---

## [0.4.10.4] - 2026-10-23
### Changed
- **Millisecond Precision for Server Clock (`/v1/time`):** Added `timestamp_ms` to `/v1/time` endpoint response to support sub-second NTP synchronization and eliminate truncation drift in clients.

---

## [0.4.10.3] - 2026-10-22
### Fixed
- **Nearby Stops Distance-Ordered Truncation Fix (`/v1/stops/nearby`):** Resolved a critical bug where NTCAPI nearby responses were truncated to `limit` prior to sorting by distance. All candidate stops within `radius` are now calculated and sorted by ascending `distance_m` before the `limit` slice is returned, guaranteeing the true closest stops are always returned first even when querying broad radiuses (e.g. 2000m).

### Added
- **NTP-Synchronized Server Time Endpoint (`/v1/time`, `/time`):** Added lightweight, rate-limited system endpoint returning server UTC ISO timestamp, Turkey local time (`Europe/Istanbul` formatted `HH:mm:ss`), Unix timestamp, and time source attribution (`TÜBİTAK UME NTP`).

---

## [0.4.10.2] - 2026-10-22
### Added & Adaptive Multi-Proxy Pool Routing
- **Adaptive SOAP Multi-Proxy Pool (`SoapRouteManager`):** Implemented direct-first upstream routing with resilient multi-proxy pool fallback. Middle always prioritizes direct upstream connections by default to prevent routing overhead.
- **Multi-Proxy Support (`SOAP_PROXY_URLS`):** Supports multiple proxy endpoints via `SOAP_PROXY_URLS` (comma/space-separated list) or `SOAP_PROXY_URL`, plus CLI argument overrides (`--soap-proxy-urls` / `--soap-proxy-url`). Zero hardcoded IP addresses or gateway hosts in repository.
- **Isolated Per-Proxy Rate Limiting:** Enforces independent rate limits on each proxy gateway (minimum 2.0s request spacing and 45 requests per 2-minute rolling window) to protect each fallback relay gateway IP from upstream municipal rate-limits or bans.
- **Least-Recently-Used Load Balancing & Failover:** Dynamically rotates requests across the coldest (least-recently-used) healthy proxies in the pool. Automatically isolates failing proxies with a 60-second cooldown without affecting the rest of the pool.
- **Continuous Direct Probing:** Automatically tests direct upstream health periodically (later tuned to 1 hour, `soap_direct_probe_interval = 3600.0s`). As soon as direct connectivity is restored, seamlessly resumes direct traffic without downtime.
- **Transparent User-Agent & Dynamic `via proxy` Indicator:** Dynamically appends `(via proxy; ...)` to the User-Agent when routing through fallback proxies, linking directly to `PROXY_NOTICE.md`.
- **Upstream Proxy Notice Documentation (`PROXY_NOTICE.md`):** Added comprehensive English and Turkish notice explaining open data compliance (CC-BY 4.0), reasons for fallback relay routing, and strict per-gateway rate limits (2s spacing, 45 req / 2 min cap).

---

## [0.4.10.1] - 2026-10-22
### Fixed & Upstream Outage Relay
- **Upstream Error Message Extraction**: Extracted and unescaped inner message text when `arac.iett.gov.tr` returns HTML error templates (e.g. ASP.NET/IIS `Kod: 500`), passing the raw upstream message in the exception payload with zero hardcoded UI strings.
- **503 Status Code for Upstream Failures**: Mapped upstream 500/502 errors to HTTP 503 Service Unavailable so Cloudflare edge proxies do not intercept and overwrite the JSON response with Cloudflare-branded HTML error landing pages.

---

## [0.4.10] - 2026-10-22
*Minor version bump consolidating all cumulative patch releases (0.4.9 through 0.4.9.7) into a major stability, resilience, and security release.*

### Complete Changelog Since 0.4.9

#### 1. Dynamic Plate Enrichment & Resilience (0.4.9.7)
- **On-Demand NTCAPI Plate Resolution:** Integrated `ntcapi_client.get_bus_location` (`mainGetBusLocation_basic`) to dynamically resolve canonical license plates (`34 TN 1904`) for approaching buses at stops when the full fleet SOAP snapshot is unavailable or blocked, caching mappings permanently in memory and SQLite.
- **SQLite Fallback Directory Resilience:** Added `/tmp/vehicles.db` fallback and persistent in-memory shared fallback when `/app/data` is mounted read-only or owned by root.
- **Route Bus Plate Enrichment:** Automatically populated missing license plates in route bus positions from the in-memory plate mapping store.

#### 2. Fail-Fast Upstream SOAP & Cache Isolation (0.4.9.6)
- **Fail-Fast SOAP Connection Timeouts:** Configured strict connection timeouts (`connect=2.5s`, `sock_connect=2.5s`, `total=5.0s`) on `_soap_post` and downstream HTTP calls so unresponsive upstream servers (e.g. `api.ibb.gov.tr` packet drops) fail immediately instead of blocking user requests for 30 seconds.
- **Route Stops Cache Retention & Fallback Guard:** Removed `SkipCache` bypass in `get_route_stops` when stops contain null coordinates. Bounded SOAP fallback with a 3.0-second timeout so NTCAPI stops are preserved and cached permanently rather than forcing 30-second delays on every route page visit.
- **Resilient Announcement Aggregation:** Wrapped global announcement retrieval with a 2.5-3.0 second timeout and extended the negative cache TTL from 60s to 300s during upstream outages. Ensures stop-specific Mobiett announcements display instantly even when central SOAP announcements are offline.
- **Bounded Stop Detail Resolution:** Enforced 3-second SOAP timeouts in `get_stop_detail` so fast Mobiett stop coordinates are returned immediately without waiting for stalled SOAP tasks.

#### 3. Security & Comprehensive Rate Limiting (0.4.9.5)
- **Global Rate Limiting Overhaul:** Added explicit `@limiter.limit` decorators to every single API endpoint across all routers (fleet, routes, stops, arac, garages, traffic, announcements, health).
- **Abuse & Scraping Mitigation:** Restricted manual fleet refresh to `5/minute`, captcha generation and session creation to `30/minute`, large traffic segments payload to `30/minute`, and official scraper to `20/minute`.
- **Security Response Headers:** Enforced `X-Content-Type-Options: nosniff` and `X-Frame-Options: DENY` on all HTTP responses.
- **Internal Helper Isolation:** Decoupled internal service calls from rate-limited endpoint handlers to prevent SlowAPI request context collisions during inter-router calls.

#### 4. Zero Suppression Strict Typing (0.4.9.4)
- **Strict Typing:** Eliminated all `# type: ignore` suppressions across entire backend (`app/` and `tests/`), making the codebase 100% strictly typed under Pyright and Ruff.
- **Generic Cache Helper:** Made `cache_get_or_fetch` generic over `TypeVar("T")`, ensuring return types propagate cleanly to callers without implicit `Any` conversions.
- **Pydantic v2 Hydration:** Replaced dictionary unpacking with `model_validate` and `model_copy` across stop arrivals, route stops, and announcement routers.
- **Aiohttp Trace Protocol:** Explicitly typed `SimpleNamespace` context parameters for request tracing hooks.

#### 5. CI/CD & Performance Hardening (0.4.9.2)
- **CI/CD Action Versions & Caching:** Upgraded GitHub Actions to valid stable versions (`checkout@v4`, `setup-python@v5`), scoped concurrency cancellation to preserve tag builds, and enabled `cache-to: type=gha,mode=max` in Docker workflows.
- **Async Event Loop Offloading:** Offloaded all CPU-bound BeautifulSoup HTML tree parsing routines to worker threads via `asyncio.to_thread`.
- **Session Lifecycle:** Reused FastAPI shared `aiohttp.ClientSession` in `arac.py` with transient session fallback for isolated tests.
- **Cache Thread Safety:** Added bounded retry loop to `get_cache_stats()` for dictionary mutation resilience.

#### 6. Resilient Fallbacks & Memory Bounding (0.4.9.1)
- **Stop Arrivals SOAP Failover:** Implemented automatic fallback to SOAP `GetHatOtoKonum_json` when NTCAPI fails or returns empty/invalid arrivals.
- **Bounded In-Memory Vehicle Cache (LRU):** Converted in-memory dictionaries in `app/services/vehicle_cache.py` to `collections.OrderedDict` with bounded size (`max_size=500`) and LRU eviction.
- **Synchronized 401 Token Refresh:** Added `asyncio.Lock` synchronization to `iett_client.py` and `arac_client.py` token invalidation and refresh logic to prevent concurrent request stampedes.

#### 7. Core Capabilities Introduced in 0.4.9
- **Official IETT Announcements Endpoint (`GET /v1/announcements/official`):** Scrapes official announcements from `iett.istanbul/announcement/Index` with pagination, 1-hour TTL, and 24-hour stale fallback.
- **Turkish License Plate Normalization:** Added canonical `normalize_plate` formatting (`34 HO 1900`) across all layers while maintaining dash/space-agnostic $O(1)$ lookup.
- **ARAC Freshness & Cache Metadata:** Added `server_time` (ISO-8601 UTC) and `cached` boolean flags to ARAC responses.
- **Health Endpoint Version Exposure:** Exposed `"version": app.version` in `/health` and `/healthz`.

---

## [0.4.9.7] - 2026-10-22
### Fixed & Resilience
- **Dynamic NTCAPI Plate Resolution:** Resolved vehicle license plates on-demand via `ntcapi_client.get_bus_location` for approaching buses when full fleet SOAP snapshot is unavailable or blocked, recording mappings into memory and persistent cache.
- **SQLite Fallback Directory Resilience:** Added `/tmp/vehicles.db` fallback and persistent in-memory shared fallback if `/app/data` is mounted read-only or owned by root.
- **Route Bus Plate Enrichment:** Automatically populated missing license plates in route bus positions from the in-memory plate mapping store.

---

## [0.4.9.6] - 2026-10-22
### Fixed & Performance
- **Fail-Fast SOAP Connection Timeouts:** Configured strict connection timeouts (`connect=2.5s`, `sock_connect=2.5s`, `total=5.0s`) on `_soap_post` and downstream HTTP calls so that unresponsive upstream servers (e.g. `api.ibb.gov.tr` packet drops) fail immediately instead of blocking user requests for 30 seconds.
- **Route Stops Cache Retention & Fallback Guard:** Removed `SkipCache` bypass in `get_route_stops` when stops contain null coordinates. Bounded SOAP fallback with a 3.0-second timeout so NTCAPI stops are preserved and cached permanently rather than forcing 30-second delays on every route page visit.
- **Resilient Announcement Aggregation:** Wrapped global announcement retrieval with a 2.5-3.0 second timeout and extended the negative cache TTL from 60s to 300s during upstream outages. Ensures stop-specific Mobiett announcements display instantly even when central SOAP announcements are offline.
- **Bounded Stop Detail Resolution:** Enforced 3-second SOAP timeouts in `get_stop_detail` so fast Mobiett stop coordinates are returned immediately without waiting for stalled SOAP tasks.

---

## [0.4.9.5] - 2026-10-22
### Security & Rate Limiting
- **Global Rate Limiting Overhaul:** Added explicit `@limiter.limit` decorators to every single API endpoint across all routers (fleet, routes, stops, arac, garages, traffic, announcements, health).
- **Abuse & Scraping Mitigation:** Restricted manual fleet refresh to `5/minute`, captcha generation and session creation to `30/minute`, large traffic segments payload to `30/minute`, and official scraper to `20/minute`.
- **Security Response Headers:** Enforced `X-Content-Type-Options: nosniff` and `X-Frame-Options: DENY` on all HTTP responses.
- **Internal Helper Isolation:** Decoupled internal service calls from rate-limited endpoint handlers to prevent SlowAPI request context collisions during inter-router calls.

---

## [0.4.9.4] - 2026-10-19
### Refactored & Type Safety
- **Zero Suppression Strict Typing:** Eliminated all `# type: ignore` suppressions across entire backend (`app/` and `tests/`), making the codebase 100% strictly typed under Pyright and Ruff.
- **Generic Cache Helper:** Made `cache_get_or_fetch` generic over `TypeVar("T")`, ensuring return types propagate cleanly to callers without implicit `Any` conversions.
- **Pydantic v2 Hydration:** Replaced dictionary unpacking with `model_validate` and `model_copy` across stop arrivals, route stops, and announcement routers.
- **Aiohttp Trace Protocol:** Explicitly typed `SimpleNamespace` context parameters for request tracing hooks.
- **Version Synchronized:** Bumped version to `0.4.9.4` in sync with `iett-pwa`.

---

## [0.4.9.2] - 2026-10-18
### Fixed & Hardened
- **CI/CD Action Versions & Caching:** Upgraded GitHub Actions to valid stable versions (`checkout@v4`, `setup-python@v5`), scoped concurrency cancellation to preserve tag builds, and enabled `cache-to: type=gha,mode=max` in Docker workflows.
- **Async Event Loop Offloading:** Offloaded all CPU-bound BeautifulSoup HTML tree parsing routines to worker threads via `asyncio.to_thread`.
- **Session Lifecycle:** Reused FastAPI shared `aiohttp.ClientSession` in `arac.py` with transient session fallback for isolated tests.
- **Cache Thread Safety:** Added bounded retry loop to `get_cache_stats()` for dictionary mutation resilience.
- **Test Coverage:** Added direct unit tests for route/stop scraping and vehicle details (overall coverage increased to 89%).

---

## [0.4.9.1] - 2026-10-18
### Fixed & Resilient Fallbacks
- **Stop Arrivals SOAP Failover:** Implemented automatic fallback to SOAP `GetHatOtoKonum_json` in `app/routers/stops.py` and `app/services/iett_client.py` when NTCAPI fails or returns empty/invalid arrivals, preventing empty stop arrival screens during upstream NTCAPI outages.
- **Bounded In-Memory Vehicle Cache (LRU):** Converted in-memory dictionaries in `app/services/vehicle_cache.py` to `collections.OrderedDict` with bounded size (`max_size=500`, configurable via `app/config.py`) and LRU eviction, eliminating potential memory leaks under high-volume traffic.
- **Synchronized 401 Token Refresh:** Added `asyncio.Lock` synchronization to `iett_client.py` and `arac_client.py` token invalidation and refresh logic to prevent concurrent request stampedes and 401 cascading retry storms.
- **Pre-computed Normalizations:** Optimized arrival dataclasses and traffic speed normalizations across `app/routers/traffic.py` and `app/services/normalizers/arrivals.py`.

---

## [0.4.9] - 2026-10-18
### Added
- **Official IETT Announcements Endpoint (`GET /v1/announcements/official`):** Scrapes and normalizes official corporate announcements from `iett.istanbul/announcement/Index` with pagination (`page=0..100`), 1-hour in-memory TTL caching, 24-hour stale fallback resilience, URL scheme hardening, and `20/minute` rate limiting.
- **Turkish License Plate Normalization (`app/services/normalizers/plate.py`):** Added canonical `normalize_plate` formatting (`34 HO 1900`) across all SOAP, NTCAPI, ARAC, and SQLite persistence layers while maintaining dash/space-agnostic $O(1)$ lookup in `_plate_fleet`.
- **ARAC Freshness & Cache Metadata:** Added `server_time` (ISO-8601 UTC) and `cached` boolean flags to `/v1/arac/fleet/{kapino}/auto-detail` and `/v1/arac/fleet/{kapino}/detail` responses.
- **Health Endpoint Version Exposure:** Exposed `"version": app.version` in `GET /health` and `GET /healthz`.

### Security & Hardening
- **Global & Endpoint Rate Limiting:** Added a baseline `120/minute` global default rate limit on SlowAPI `Limiter` in addition to strict per-endpoint rate limits (`10/minute` on `/v1/stops/{dcode}/arrivals/raw` and `/v1/arac/fleet/{kapino}/auto-detail`, `20/minute` on `/v1/announcements/official`, `30/minute` on `/v1/arac/suggest` and `/v1/arac/fleet/{kapino}/detail`, `60/minute` on ARAC captcha/session creation).
- **Strict Path & Query Validation:** Enforced regex and length bounds across all route/stop/fleet/batch endpoints (`dcode` `^\d{4,10}$`, `hat_kodu` and `kapino` `^[A-Za-z0-9_ -]+$`, search `q` `max_length=50`, batch `routes` `max_length=500`).
- **Error Shielding & Redaction:** Wrapped `scrape_route_info` and `scrape_stop_info` upstream errors to return clean HTTP `502` responses instead of `500`, and redacted raw background task exception strings from `/health`.
- **Thread-Safe SQLite Lifecycle:** Added double-checked locking (`_lock`) to `vehicle_cache.get_db_connection()`, clean shutdown teardown via `vehicle_cache.close_connection()`, and pre-created `/app/data` with `appuser` ownership in `Dockerfile`.

### Dependencies & Tests
- Bumped `pydantic>=2.13.5`, `pydantic-settings>=2.15.0`, `lxml>=6.1.3`, `ruff>=0.16.6`, and `pyright>=1.1.413`.
- Expanded test suite to **401/401 passing tests** (0 Ruff lint/format issues, 0 Pyright errors).

---

## [0.4.8.1] - 2026-10-11
### Fixed
- **Dynamic ARAC Challenge Hashes:** Removed single-use hash caching in `arac_client.py` and `vehicle_cache.py`. Upstream ARAC challenge hashes expire or fail upon reuse, so fresh hashes are generated per query while durable doorNumber <-> plate mappings remain persistently cached.
- **SQLite Write Deduplication & Async Offloading:** Added in-memory deduplication `_known_plate_mappings` to prevent redundant SQLite writes for recurring fleet vehicles, and offloaded fleet batch writes to worker threads via `run_in_executor` to keep the event loop non-blocking.
- **O(1) `find_bus_in_fleet`:** Replaced full fleet list identity comparison (`list(_fleet.values())`) with direct dictionary lookups.
- **Configurable DB Path:** Added `vehicle_cache_path` to `app/config.py` (default: `data/vehicles.db`, `:memory:` during testing) eliminating environment inspection.
- **Docker Persistence:** Mounted `./data:/app/data` volume in `docker-compose.yml` to preserve the persistent vehicle database across container restarts.

### Tests
- Verified 389/389 tests passing (100% green).

---

## [0.4.8] - 2026-10-11
### Added
- **Persistent SQLite Vehicle & Plate Cache:** Built a thread-safe, WAL-mode persistent SQLite cache (`data/vehicles.db`) caching canonical `clean_kapino <-> clean_plate` pairs and doorNumber/plate mappings, plus upstream ARAC hashes with TTL freshness.
- **Stop & Fleet Plate Enrichment:** Connected `get_plate_by_kapino` directly to the persistent vehicle cache. Buses offline or absent from the live 30s snapshot now reliably resolve license plates on StopPage and Fleet detail endpoints.
- **Smart Dash/Space/Case Agnostic Matching:** Added $O(1)$ lookup via `_clean_fleet` and `_plate_fleet` in `deps.py` and `fleet.py`.
- **Enriched Stop Search:** Added `direction` and `district` properties to `StopSearchResult` models and enriched `/v1/stops/search` responses from the in-memory stop catalog.
- **Cold-Start Stop Search Protection:** Bypassed 300s search caching when stop index is still initializing to prevent cache poisoning with un-enriched records.

### Fixed
- **License Plate Search Flooding:** Fixed plate searches to send full plate strings instead of numeric extraction (avoiding arbitrary "34" query flooding on Istanbul transit).
- **Search Hit Harvesting:** Every upstream query to `GetAllVehicleSelectList` now automatically batch-upserts all 50-100 returned vehicles into the persistent cache.
- **Arac Auto-Detail Captcha Image:** Fixed `captchaImage` key lookup in `arac.py` auto-detail flow.

### Tests
- Expanded test coverage across `vehicle_cache`, `arac_client`, `stops`, and `deps` with 384 passing tests (100% green).

---

## [0.4.6] - 2026-09-12
### Added
- Injected 676767 and 31AMK with extreme edge-case Mock Data (Stale GPS and Math Mismatches) to assist frontend UI testing.
### Fixed
- Preserved missing lat and lon fields in IETT HTML fallback normalizer, allowing fallback positions to successfully reach the client.
- Fixed scrape_route_info to adapt to IETT website DOM and param changes (hkod instead of hatKodu, extracting single string array).

## [0.4.5] - 2026-09-12
- Exclude internal/hidden stops from search results entirely (BUG-01).
- Added RouteInfo and StopInfo endpoints for detailed physical properties (BUG-04).

## [0.4.4] - 2026-09-07

### Dependencies & Maintenance
- **Dependency Upgrades:**
  - Upgraded `fastapi` to `>=0.141.1`.
  - Upgraded `lxml` to `>=6.1.2`.
  - Upgraded `slowapi` to `>=0.1.10`.
  - Upgraded `ruff` dev dependency to `>=0.16.4`.
- **CI/CD Action Updates:**
  - Updated `actions/checkout` to `v7`.
  - Updated `actions/setup-python` to `v7`.
- **Quality & Verification:**
  - Maintained 100% green test suite (370/370 pytest tests passing).
  - 0 Pyright type errors, 0 Ruff lint errors.

---

## [0.4.3] - 2026-08-27

### Added & Improved
- **Backend Test Coverage Expansion:**
  - Added dedicated test suite for `iett_scraper` (timetable HTML scraping, footnote mapping, HTTP and network error paths, 24h caching).
  - Added dedicated test suite for `notice_poller` background worker.
  - Reached 370 passing tests (100% green).
  - Backend test coverage increased to **87%**.
- **Dependencies & CI:**
  - Pinned `aiohttp>=3.10.11,<=3.11.12` for reliable `aioresponses` mock compatibility.
  - Bumped `uvicorn[standard]` to `>=0.52.4`.
  - Updated CI workflow to `actions/setup-python@v5`.

---

## [0.4.2] - 2026-08-27

### Dependencies & Maintenance
- **Dependabot Updates:** Bumped `cachetools` (>=7.1.6), `ddddocr` (>=1.6.1), `aiohttp` (>=3.14.3,<3.15), `actions/setup-python` (v7).
- **App Version Bump:** Updated FastAPI application version to `0.4.2`.
- **Test Suite:** Maintained 100% green test suite (363/363 pytest tests passing).

---

## [0.4.1] - 2026-07-27

### Dependencies & Maintenance
- **Dependabot Resolution:** Bumped and consolidated backend dependencies (`httpx>=0.28.1`, `cryptography>=49.0.0`, `pydantic>=2.13.4`, `pydantic-settings>=2.14.2`, `ruff>=0.16.0`, `pyright>=1.1.411`).
- **Aiohttp & Aioresponses Compatibility:** Pinned `aiohttp>=3.11.0,<3.13` to resolve breaking `ClientResponse` initializer mismatch with `aioresponses`.
- **Code Quality & Linter Compliance:** Configured `pyproject.toml` for `ruff 0.16.0` and `pyright 1.1.411`, fixing all import formatting and typecheck annotations across `app/` and `tests/`.
- **Test Suite:** Maintained 100% green test suite (363/363 pytest tests passing, 0 ruff errors, 0 pyright errors).

---

## [0.4.0] - 2026-07-26

### Added
- **ARAC Portal Overhaul & Auto-Captcha:** 
  - Rewrote `AracClient` to support the new `arac.iett.gov.tr` portal architecture (ASP.NET Captcha + Session cookies).
  - Integrated local CPU OCR inference via `ddddocr` (`opencv-python-headless`) to automatically solve captcha images and return `suggestedAnswer` in `POST /v1/arac/session/captcha`.
  - Added `POST /v1/arac/session/create` endpoint for captcha verification and cookie export.
  - Added unified `GET /v1/arac/fleet/{kapino}/detail` returning vehicle profile and active mission schedule in a single roundtrip.
  - Preserved all backward-compatibility helper functions (`_clip`, `_as_text`, `_to_int`, `_to_float`, `_to_bool`, `_is_html_text`, `_extract_error_message`, `_direction_letter_from_route_code`, `_status_from_arac_error`, `_ms_to_iso`, `_require_arac_session_headers`).
- **Batch Disruption Announcements:** Added `/v1/routes/announcements/batch` endpoint to batch and fetch active announcements concurrently across multiple routes.
- **SQLite & In-Memory Caching:** Upgraded caching layer with SQLite persistent caching, stale-while-revalidate policies, and LazyLock synchronization.
- **Variant Stop & Route Indexing:** Extended in-memory stops indexer to index stops by sub-route variant code.

### Fixed
- **Docker Footprint:** Replaced heavy `opencv-python` GUI dependency with lightweight `opencv-python-headless`.
- **Test Suite Restoration:** Restored and updated full backend test suite to 100% pass rate (361/361 pytest tests passing).
- **Ruff & Typing Compliance:** Resolved all Ruff formatting, linting rules, and strict type annotations across `app/` and `tests/`.

### Dependencies
- Updated `httpx>=0.28.1`, `aiohttp`, `ruff`, `pytest`, `pytest-asyncio`, and `aioresponses`.

---

## [0.3.25] - 2026-05-30

### Fixed
- Fixed memory leak and zombie bus issues in fleet poller by purging stale buses during full snapshots.
- Implemented `SkipCache` handling to prevent caching of invalid or coord-less stops.
- Created robust `sweep_forever` background daemon to continuously garbage collect expired cache entries.
- Fixed time consistency bugs by explicitly using `time.monotonic()` for all TTL operations.
- Corrected typos and mocked data structure errors in test suites.

---

## [0.3.24] - 2026-05-30

### Fixed
- Fixed token expiry logic in ntcapi client to guard against clock skew generating negative token lifespans.
- Fixed uncached IettClient bypass in stops.py arrivals `via` filtering by routing through the cached router endpoint.
- Fixed deadlock in `requestGps` on the frontend where failed `getCurrentPosition` caused permanent lockout.
- Fixed silent exception swallowing on frontend ARAC captcha refresh failure.
- Fixed fetch retry logic in the frontend client to properly recreate a fresh `AbortSignal` for retry execution.
- Fixed focus trap bug in `StopPage.tsx` where tabbing while focus was outside the dialog bypassed the trap.

---

## [0.3.23] - 2026-05-30

### Fixed
- Fixed backend tests failing due to endpoint swap from IETT SOAP to Mobiett JSON endpoints. Mocked `ntcapi.iett.istanbul` properly.

---

## [0.3.18] - 2026-05-30

### Fixed
- Replaced dead IETT SOAP endpoints with official Mobiett JSON endpoints (`ntcapi.iett.istanbul`).
- Search stops, search routes, route schedules, and route live fleets now successfully retrieve data via the new API.
- Re-architected `IettClient` and `MobiettClient` initialization to ensure OAuth2 cache survival and avoid request amplification.
