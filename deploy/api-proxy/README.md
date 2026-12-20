# External API & MCP Reverse Proxy (`iett-api-proxy`)

This directory provides the optional external-only nginx reverse proxy template (**Topology B**) used to serve `iettapi.pcislocked.net` in hosted production while keeping `iett-middle` 100% standalone for self-hosters and keeping `iett-pwa` (`iett.pcislocked.net`) strictly isolated.

## Architecture Summary

- **Image:** `nginx:1.27.5-alpine` (requires nginx `>= 1.27.3` for OSS runtime DNS `resolve` on `upstream`).
- **Network:** Attach to the shared Docker bridge network (e.g., `managednet`) alongside `iett-middle` and `cloudflared` so Docker embedded DNS (`127.0.0.11`) resolves `iett-middle:8000`.
- **Tunnel Routing:** Point Cloudflare Zero Trust Tunnel public hostname `iettapi.pcislocked.net` to `http://iett-api-proxy:80`. Do **not** point `iettapi.pcislocked.net` to `iett-pwa`.
- **Header Isolation:** `nginx.conf` never injects `X-IETT-Internal-Token` and explicitly strips any client-supplied `X-IETT-Internal-Token`, `X-IETT-Surface`, and `X-IETT-Client` headers on every proxied location.
- **Pre-Python Defenses:** Unknown `Host` headers receive `444`; `/health`, `/healthz`, `/v1/health`, `/docs`, `/redoc`, `/openapi.json` return `404`; bulk/internal endpoints (`/v1/fleet`, `/v1/fleet/refresh`, `/v1/arac/*`, `/v1/traffic/segments`, `*/arrivals/raw`) return `403`; request buffering, `5s` timeouts, `16k` MCP body cap, per-IP + aggregate `limit_conn`/`limit_req`, and `403`/`429` log suppression are enforced at the proxy layer.

## Example Compose Service Snippet

Mount `deploy/api-proxy/nginx.conf` read-only into `/etc/nginx/conf.d/default.conf`:

```yaml
services:
  iett-api-proxy:
    image: nginx:1.27.5-alpine
    container_name: iett-api-proxy
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /var/cache/nginx
      - /var/run
    volumes:
      - ./deploy/api-proxy/nginx.conf:/etc/nginx/conf.d/default.conf:ro
    networks:
      - managednet
```

## Required `iett-middle` Environment Variables

Configure these variables on the `iett-middle` container when enabling the hosted external surface:

| Variable | Recommended Hosted Value | Notes |
|---|---|---|
| `INTERNAL_API_TOKEN` | `<strong-random-token>` | **Mandatory** in hosted production when `ENABLE_EXTERNAL_API_SURFACE=true`. Injected exclusively by `iett-pwa`, never by `iett-api-proxy`. |
| `ENABLE_EXTERNAL_API_SURFACE` | `true` | Enables scoped `X-API-Key` REST access (`/` , `/llms.txt`, and `/v1/policy` are static discovery routes available for `GET`/`HEAD`). |
| `ENABLE_MCP` | `true` | Enables stateless Streamable HTTP `/mcp`. Default revision `2025-11-25`, also supports `2025-06-18` and `2025-03-26`. |
| `EXTERNAL_POLICY_FILE` | `/run/secrets/external_policy.json` *(or mounted RO outside repo)* | Startup-only private JSON policy file mounted read-only (see `external_policy.example.json`). Never commit real keys or client data to Git. Missing/invalid file fails closed for external access without affecting `iett-pwa`. |
| `TRUSTED_PROXY_IPS` | `<iett-pwa-ip>/32,<iett-api-proxy-ip>/32,127.0.0.1/32` | **Mandatory** in hosted production when `ENABLE_EXTERNAL_API_SURFACE=true`. Use exact container IPs (not a broad shared subnet) so only your proxies can supply `CF-Connecting-IP` and `CF-IPCountry`. |
| `TRUSTED_PWA_PROXY_IPS` | `<iett-pwa-ip>/32` | Explicit peer IP permitted to present `X-IETT-Internal-Token`. Must **not** include `iett-api-proxy`. |
| `ALLOW_LEGACY_KNOWN_CONSUMERS` | `false` *(or `true` in Phase 1 only)* | Enables time-bounded `legacy_grace_rules` during Phase 1 migration. Set `false` in Phase 2 to disable all grace rules immediately. |
| `MCP_REQUIRE_API_KEY_FOR_FOREIGN` | `false` *(M1 default)* | **M2 emergency kill-switch:** flip to `true` to require `X-API-Key` for all non-TR `/mcp` callers while keeping TR keyless `/mcp` and keyed international callers working. |
| `EXTERNAL_LOG_PSEUDONYM_SALT` | `<strong-random-value>` | Optional salt for keyed one-way BLAKE2b IP pseudonyms in external/MCP logs (raw IPs are never logged). |

## Cloudflare Free `nogavur` WAF Guidance (M1 Default + M2 Kill-Switch)

To allow international AI assistants to reach `/mcp` and discovery docs without consuming an extra Cloudflare Free WAF custom rule slot:

1. **Fold a narrow exception into existing Custom Rule #1 (`nogavur`):**
   - Continue blocking non-TR traffic (`ip.geoip.country ne "TR"`) across `iett.pcislocked.net` and `iettapi.pcislocked.net/v1/*` (except `/v1/policy`).
   - Exempt **only** requests where `http.host eq "iettapi.pcislocked.net"` AND one of the following matches:
     - `http.request.uri.path eq "/mcp"` and `http.request.method eq "POST"` and `http.request.headers["content-type"][0] contains "application/json"`
     - `http.request.uri.path eq "/mcp"` and `http.request.method in {"GET" "OPTIONS"}`
     - `http.request.uri.path in {"/" "/llms.txt" "/v1/policy" "/icon.png" "/icon.svg" "/favicon.ico"}` and `http.request.method in {"GET" "HEAD"}`
2. **Do NOT add blanket ASN exemptions** (e.g., do not exempt `AS13335` / Cloudflare WARP globally).
3. **Edge-cache discovery docs:** Optionally cache `GET /llms.txt`, `GET /`, and `GET /v1/policy` briefly at the Cloudflare edge.
4. **Emergency Kill-Switch (M2):** If anonymous international `/mcp` traffic experiences abuse, set `MCP_REQUIRE_API_KEY_FOR_FOREIGN=true` on `iett-middle` (no Cloudflare rule changes required). Anonymous non-TR `/mcp` calls immediately require `X-API-Key`, while TR keyless `/mcp` and keyed international clients remain unaffected.
