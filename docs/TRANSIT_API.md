# Transit data guide

## Hangi veriyi kullanmalıyım?

Durakta bekleyen yolcu için **tahmini varış**, ilk ve son sefer için **planlanan kalkış**, gün içindeki yoğunluğu karşılaştırmak için **sefer sıklığı** kullanın. Metrobüs özetindeki aralık, koridorun farklı noktalarından kalkan araçları birlikte değerlendirir. Belirli bir peronda aynı sıklıkta araç geçeceği anlamına gelmez.

Yapay zekâ asistanları [MCP araçlarını](../llms.txt) kullanabilir. Kişisel uygulamanız için [kapsamı sınırlı ücretsiz anahtar](../PUBLIC_USAGE_POLICY.md) isteyebilirsiniz. Ana sayfa paketi ve Metrobüs özeti resmi PWA'nın kendi kaynağından veya kendi Middle kurulumunuzdan kullanılabilir. Dış ağ geçidi bu iki ucu açmaz.

## Choose an access path

| Need | Entry point | Boundary |
|---|---|---|
| Learn the current policy | `GET https://iettapi.pcislocked.net/v1/policy` | Public. Check `mcp.public_limits` and the negotiated protocol versions. |
| Answer one transit question | `POST https://iettapi.pcislocked.net/mcp` | Rate-limited, read-only MCP. The operator can require a key outside Türkiye. |
| Integrate a low-volume personal tool | Approved `GET` paths on `https://iettapi.pcislocked.net/v1/` | Send `X-API-Key` from a trusted backend. Each key has its own scope and budget. |
| Use the Home bundle or corridor summary | Same-origin PWA or your own instance | The external proxy only admits GET for REST and the application restricts allowed paths. A key does not enable these endpoints. |
| Display a stop or route on a dashboard | [PWA embed guide](https://github.com/pcislocked/iett-pwa/blob/master/docs/EMBED_KIOSK.md) | The iframe handles its own requests. No credentials in the frame URL. |

For self-hosting, keep caching and [outbound limits](../PROXY_NOTICE.md) enabled. The examples below use relative paths on your own instance. Keep the public PWA origin out of scripts.

## Load the Home screen

Send `POST /v1/home/bundle` with `Content-Type: application/json`. Omit coordinates for a board that only uses saved stops.

```json
{
  "stop_codes": ["301341", "114071"],
  "route_codes": ["UK", "34AS"],
  "lat": 40.9915,
  "lon": 29.0239,
  "radius_m": 500,
  "nearby_limit": 5,
  "include_nearby_arrivals": true,
  "include_global_notices": true,
  "include_official_announcements": false
}
```

The handler keeps the first 20 distinct valid stop codes and 10 route codes in input order. Send stop codes as strings of 4–10 digits. Route codes are trimmed and uppercased. Nearby search runs only when both coordinates are present. The radius is 50–2,000 metres (default 500) and the nearby limit is 1–15 (default 5). The three switches above show their defaults.

Up to five of the first nearby results can add arrivals, for at most 25 stops with 20 arrival rows each. Twelve stop or route tasks can run at once (`BUNDLE_MAX_CONCURRENCY`). The endpoint limit is 240 requests per minute. Pass optional `exclude_stop_codes` (up to 25) to avoid re-hydrating stops already rendered from an earlier viewport batch.

For progressive viewport rendering, prefer `POST /v1/home/bundle/stream` (`Accept: application/x-ndjson`). It emits an immediate `meta` line (`server_time`, `nearby`, `global_notices`), streams slim `stop` (top 4 arrivals) and `route` (upcoming departures for today's Istanbul day type) lines in completion order, and closes with a `done` summary line (`X-Accel-Buffering: no`, `Cache-Control: no-cache, no-store, no-transform`). Full canonical stop arrivals, fleet positions, and full multi-day schedules are still cached server-side so follow-up stop/route views hit RAM cache immediately. `GET /v1/routes/{hat_kodu}/schedule?lite=1` applies the same upcoming-departure projection at read time without trimming the cached schedule.

| Response field | How to use it |
|---|---|
| `server_time.timestamp_ms` | Unix milliseconds for the server clock. This is separate from the age of each cached arrival list. |
| `stops[code].detail` | Stop name and location when available. Preserve a user's custom label. |
| `stops[code].arrivals`, `arrivals_updated_at`, `error` | Read the per-stop UTC timestamp when present. An empty list with an error means the lookup failed in whole or in part. Keep any usable fields. |
| `nearby` | Ordered nearby results. A stop can appear here without an entry in `stops`. Missing coordinates and lookup failures can both yield an empty array. |
| `routes[code].metadata`, `schedule`, `error` | Use each successful section independently. A schedule failure can leave valid metadata. |
| `global_notices`, `official_announcements` | Cached system notices and optional first page of official notices. The latter can be null when disabled or unavailable. |

Handle item errors even on HTTP 200. The PWA refreshes visible items every 30 seconds by default (`force=false`). It falls back from `/v1/home/bundle/stream` to `/v1/home/bundle`, and then to individual lookups for older servers returning 404, 405 or 501. A 429, 503 or temporary outage never triggers a retry storm for every saved row.

## Read a Metrobüs timetable

`GET /v1/metrobus/summary` uses the Istanbul calendar day. For a different timetable, pass `?day_type=H` (weekday), `C` (Saturday) or `P` (Sunday). Invalid day codes return 422. For a different day type, expect inactive indicators and a null next departure.

The summary combines 34G, 34BZ, 34AS, 34C, 34Z, 34B, 34, 34A, 34T and 34U. Each line uses its G departures when available, otherwise the available departures for the day. The calculation removes duplicate departure minutes. The corridor range uses the central portion of the sorted gaps between distinct minutes, so it describes typical planned spacing.

| Istanbul time | Regime ID |
|---|---|
| 01:00–05:00 | `night` |
| 05:00–10:00 | `morning-peak` |
| 10:00–16:00 | `daytime` |
| 16:00–20:00 | `evening-peak` |
| 20:00–01:00 | `late-evening` |

Windows include the start and exclude the end. For example, 00:30 belongs to the late evening. Empty windows are omitted.

- Use `regimes[].active_lines`, `line_frequencies`, `min_interval_min`, `max_interval_min` and `is_active_now` for the period overview. Leave unknown intervals blank.
- Use `lines[].bands`, `first_departure`, `last_departure`, `next_departure` and `active_now` for individual lines. An active timetable does not establish a live vehicle count.
- Check `failed_lines` before interpreting a missing line as inactive. Check `announcements_degraded` before interpreting an empty notice list as all clear. Up to 20 deduplicated notices are included.
- `generated_at` dates the cached base in UTC. `server_time` is the current Istanbul clock. Current flags are recomputed for the response. The base is cached per day type for roughly 600 seconds with jitter and a 3,600-second stale setting. Partial refreshes do not replace a complete cached summary. The endpoint limit is 120 requests per minute.

For vehicle maps, `route_variant` is optional and depends on the upstream YBS feed. On UK, `UK_G_D0` is the full ring, `UK_G_D7104` runs Kadıköy → Uzunçayır and `UK_D_D7105` runs Uzunçayır → Kadıköy. The PWA omits the unused `UK_G_D7178` timetable variant. Avoid inferring a short trip solely from a missing variant.

## Additive telemetry, degraded envelopes & cache controls

All v0.5.3 fields are additive and default to `null` when unavailable from a fallback source:

- **Stop arrivals (`GET /v1/stops/{dcode}/arrivals`):** `amenities.bicycle`, `route_variant`, `prediction_type` (`"live"` or `"scheduled"`), `stop_order` (1-based sequence), `data_source` (`"ntcapi_ybs"` or `"iett_html"`), and `destination_is_directional` (`true` when `destination` comes from a variant-specific directional label rather than a static line name or HTML fallback). Home NDJSON slim payloads remain compact.
- **Route buses (`GET /v1/routes/{hat_kodu}/buses`):** `last_stop_passed_at`, `last_stop_passed_age_s` (computed server-side in a single local clock domain), `last_stop_code`, `last_stop_name` (resolved strictly per depar variant from the persistent route cache, with bounded cold-route auto-warming on first access), and `last_stop_distance_m` (integer Haversine distance in metres between the vehicle's live GPS coordinates and the resolved last passed stop).
- **Stop announcements (`GET /v1/stops/{dcode}/announcements`):** Bare calls continue returning `Announcement[]`. Pass `?envelope=true` to receive `{ "items": Announcement[], "degraded": boolean, "failed_sources": ("global" | "stop")[] }` so clients can distinguish upstream source failures from an empty notice list.
- **Fleet status (`GET /v1/fleet/meta`):** Returns `bus_count`, `updated_at`, `is_full_snapshot` (`updated_at !== null`), `age_seconds` (seconds since last full snapshot, or `null`), and `stale` (`true` when `age_seconds` exceeds the fleet stale threshold or no full snapshot arrived past startup grace).
- **Entity cache metadata & force-refresh:** `GET /v1/routes/{hat_kodu}/info` and `GET /v1/stops/{dcode}/info` include `cache_info` (`cached_at`, `age_seconds`, `source`: `"disk" | "memory" | "live"`, `refresh_cooldown_remaining_s`). Same-origin PWA clients can trigger `POST /v1/routes/{hat_kodu}/cache/refresh` or `POST /v1/stops/{dcode}/cache/refresh` (strictly rate-limited to a shared 3/minute burst across routes and stops, 20/hour per IP, and a 5-minute (300s) global per-entity cooldown; all `429` responses include `Retry-After`, with the SlowAPI `3/minute` burst returning `{"error": ...}` and the `refresh_guard` `20/hour` / `300s` entity guards returning `{"detail": ..., "retry_after_seconds": ...}`; returns `503` during upstream cooldown). External API keys do not expose cache-refresh endpoints.

## Ask an assistant for a single overview

Follow the [MCP initialization example and headers](../llms.txt). Send each JSON-RPC object as its own POST. After initialization, inspect the server's advertised tools.

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
```

For a route's next three departures and notices, omit vehicle positions to keep the result small.

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_route_overview","arguments":{"route_code":"34AS","next_departures":3,"include_buses":false}}}
```

| Tool | Request and result limits |
|---|---|
| `get_nearby_departures` | Supply `lat`, `lon`. Default radius 500 m (50–2,000), default `limit_stops` 4 (1–5). Up to 10 arrivals per stop. Set `include_announcements` to true for up to five notices per stop. |
| `get_stop_overview` | Supply `stop_code`, 1–5 `stop_codes`, or a 2–50 character `query` for the top three matches. Optional `via_stop_code`. Up to 15 arrivals and five notices per stop. Notices default on. |
| `get_route_overview` | Supply `route_code`. Vehicles, schedules and notices default on. Up to 25 vehicles, eight frequency bands per direction and ten notices. `next_departures` defaults to 5 (1–15). `schedule.directions[dir].total_departures` reports deduplicated per-minute departures for the active Istanbul `day_type` and direction, matching `frequency_bands`. |

For a successful tool call, parse `result.content[0].text` as JSON. Route schedules group `upcoming_departures` by `schedule.directions`. Open `live_url` for the selected entity or `metrobus_url` for the entire corridor. Check `error` and `result.isError` first. The tool text limit is 24 KiB and the request limit is 16 KiB. Reduce the requested scope when `truncated` is true.

## Recover without amplifying an outage

- **403 or 405** — Verify the host, allowed method and key scope. Do not retry the same denied request.
- **422** — Correct the input, such as a radius outside the supported range or a day code other than H, C or P.
- **429** — Pause and respect `Retry-After`. The external gateway and the upstream dispatch budget are separate limits. Space out subsequent requests.
- **Timeout or 5xx** — Keep the last snapshot with its original timestamp, indicate that data may be stale and retry with increasing delays. Avoid forcing refreshes.
