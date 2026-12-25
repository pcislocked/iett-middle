"""Application configuration via environment variables / .env file."""

import ipaddress
import re
import sys
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network
_DEFAULT_PROXY_IPS = (
    "127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fd7a:115c:a1e0::/48"
)


@lru_cache(maxsize=8)
def _proxy_networks(raw: str) -> tuple[_Network, ...]:
    networks: list[_Network] = []
    for token in raw.split(","):
        try:
            networks.append(ipaddress.ip_network(token.strip()))
        except ValueError:
            # A malformed explicit allowlist must never restore the default networks.
            continue
    return tuple(networks)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    iett_soap_base: str = "https://api.ibb.gov.tr/iett"
    iett_rest_base: str = "https://iett.istanbul"

    trafik_base: str = "https://tkmservices.ibb.gov.tr/web/api/TrafficData/v1"
    osrm_base: str = "https://router.project-osrm.org"

    cache_ttl_fleet: int = 30
    cache_max_size: int = 3000
    cache_force_refresh_cooldown_seconds: int = 3600
    cache_force_refresh_ip_hourly_max: int = 5
    cache_ttl_arrivals: int = 30
    arrivals_force_refresh_cooldown: int = 10
    arrivals_plate_enrichment_max: int = 2
    cache_ttl_route_buses: int = 15
    cache_stale_ttl_route_buses: int = 90
    cache_ttl_stops: int = 86400
    cache_ttl_route_metadata: int = 21600
    cache_ttl_schedule: int = 3600
    cache_ttl_announcements: int = 300
    cache_ttl_traffic: int = 30
    cache_stale_ttl_traffic: int = 600
    cache_ttl_search: int = 300
    cache_stale_ttl: int = 60

    # Anti-scraping cardinality cap on /v1/routes/{hat_kodu}/buses per client
    route_buses_distinct_limit: int = 40
    route_buses_distinct_window_seconds: float = 300.0

    # On-demand fleet refresh — stale threshold (seconds)
    fleet_poll_interval: int = 30  # max age before a background refresh is triggered
    fleet_cache_max_age: int = 900  # force refresh every 15 min to prevent 6h+ stale FILO data
    fleet_manual_refresh_cooldown: int = 10  # minimum gap between POST /v1/fleet/refresh calls
    fleet_trail_minutes: int = 5  # how many minutes of trail to keep per bus

    # ntcapi.iett.istanbul — private IETT API (direct-only; never routed via SOAP_PROXY_URLS)
    ntcapi_client_id: str = "pLwqtobYHTBshBWRrEZdSWsngOywQvHa"
    ntcapi_client_secret: str = "JERLUJgaZSygMTqoCtrhrVnvqeVGGVznktlwuOfHqmQTzjnC"
    ntcapi_scope: str = "VLCn2qErUdrr1Ehg0yxWObMW9krFb7RC service"
    ntcapi_ybs_username: str = "netuce"
    ntcapi_ybs_password: str = "n1!t8c7M1"
    ntcapi_user_agent: str | None = None
    ntcapi_max_concurrency: int = 12
    ntcapi_min_interval: float = 0.08
    ntcapi_burst_size: int = 8
    ntcapi_max_per_window: int = 180
    external_ntcapi_max_concurrency: int = 2
    external_ntcapi_max_per_window: int = 15
    ntcapi_window_seconds: float = 60.0
    ntcapi_ban_cooldown_seconds: float = 120.0
    ntcapi_consecutive_timeout_threshold: int = 3
    ntcapi_connect_timeout: float = 1.5
    ntcapi_total_timeout: float = 4.0
    ntcapi_max_queue_wait: float = 4.0

    # Progressive Home Bundle streaming & background enrichment guards
    bundle_max_concurrency: int = 12
    bundle_max_active_streams: int = 16
    bundle_stream_deadline_seconds: float = 16.0
    plate_bg_enrich_concurrency: int = 2
    plate_bg_enrich_queue_max: int = 64

    # data.ibb.gov.tr — IBB Open Data Portal API Key (passed via env IBB_DATA_API_KEY)
    ibb_data_api_key: str | None = None

    # Self-monitoring Watchdog & strictly opt-in Telegram reporter (default OFF — zero telemetry)
    enable_telegram_reporter: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_message_thread_id: int | None = None
    telegram_api_base: str = "https://api.telegram.org"
    watchdog_interval_seconds: int = 60
    watchdog_alert_cooldown_seconds: int = 900
    watchdog_error_spike_threshold: int = 15
    watchdog_error_window_seconds: int = 300
    watchdog_ntcapi_throttle_threshold: int = 25
    watchdog_ntcapi_throttle_window_seconds: int = 300
    watchdog_fleet_stale_seconds: int = 1800
    watchdog_startup_grace_seconds: int = 180
    watchdog_attach_logs_on_critical: bool = True
    watchdog_log_buffer_lines: int = 500

    @field_validator("telegram_message_thread_id", mode="before")
    @classmethod
    def _empty_thread_id_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("telegram_api_base", mode="before")
    @classmethod
    def _validate_telegram_api_base(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return "https://api.telegram.org"
            if not cleaned.startswith(("https://", "http://")):
                raise ValueError("telegram_api_base must start with https:// or http://")
            return cleaned
        return value

    log_level: str = "info"
    enable_outgoing_trace: bool = False
    port: int = 8000

    environment: str = "production"
    allow_test_backdoors: bool = False

    # Internal-only / PWA-only API access controls
    cors_allow_origins: str = ""
    require_pwa_client_header: bool = True
    require_same_origin_browser_signal: bool = True
    allowed_referer_hosts: str = "iett.pcislocked.net,localhost,127.0.0.1"
    internal_api_token: str | None = None
    enable_docs: bool = False
    trusted_proxy_ips: str = ""
    trusted_pwa_proxy_ips: str = ""

    @property
    def effective_trusted_proxy_networks(self) -> tuple[_Network, ...]:
        return _proxy_networks(self.trusted_proxy_ips.strip() or _DEFAULT_PROXY_IPS)

    @property
    def effective_trusted_pwa_proxy_networks(self) -> tuple[_Network, ...]:
        if self.trusted_pwa_proxy_ips.strip():
            return _proxy_networks(self.trusted_pwa_proxy_ips)
        return self.effective_trusted_proxy_networks

    enable_external_api_surface: bool = False
    external_policy_file: str | None = None
    allow_legacy_known_consumers: bool = False
    external_public_base_url: str = "https://iettapi.pcislocked.net"
    external_auth_fail_limit_per_min: int = 20
    external_log_pseudonym_salt: str | None = None
    rate_limit_log_interval_seconds: float = 10.0

    enable_mcp: bool = False
    mcp_max_body_bytes: int = 16384
    mcp_allowed_origins: str = ""
    mcp_require_api_key_for_foreign: bool = False
    mcp_public_rpm_tr: int = 30
    mcp_public_distinct_routes_tr: int = 15
    mcp_public_rpm_foreign: int = 30
    mcp_public_distinct_routes_foreign: int = 15
    mcp_public_global_foreign_rpm: int = 180
    mcp_control_rpm: int = 60
    mcp_log_sample_rate: float = 1.0

    @property
    def effective_mcp_allowed_origins(self) -> frozenset[str]:
        return frozenset(
            origin
            for item in self.mcp_allowed_origins.split(",")
            if (origin := item.strip().rstrip("/"))
        )

    @property
    def effective_allowed_referer_hosts(self) -> frozenset[str]:
        if not self.allowed_referer_hosts or not self.allowed_referer_hosts.strip():
            return frozenset()
        return frozenset(
            h.strip().lower() for h in self.allowed_referer_hosts.split(",") if h.strip()
        )

    # Health endpoint access control + continuously refreshed Better Stack probe allowlist
    health_restrict_ips: bool = True
    health_allow_private_ips: bool = True
    betterstack_ips_url: str = "https://incidents.betterstack.com/ips-by-cluster.json"
    betterstack_ip_refresh_seconds: int = 3600

    @property
    def effective_cors_allow_origins(self) -> list[str]:
        if not self.cors_allow_origins or not self.cors_allow_origins.strip():
            return []
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    vehicle_cache_path: str = "data/vehicles.db"
    stop_cache_path: str = "data/stops.db"
    route_cache_path: str = "data/routes.db"
    route_cache_ttl_seconds: int = 30 * 86400
    enable_route_cache_trickle: bool = True
    route_cache_trickle_min_seconds: int = 240
    route_cache_trickle_max_seconds: int = 420
    route_cache_trickle_block_sleep_seconds: int = 21600

    app_version: str = "0.5.2.3"
    proxy_notice_url: str = "https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md"
    usage_policy_url: str = (
        "https://github.com/pcislocked/iett-middle/blob/master/PUBLIC_USAGE_POLICY.md"
    )
    contact_email: str | None = "admin@pcislocked.net"

    def user_agent(self, via_proxy: bool = False) -> str:
        """Construct transparent User-Agent header with policy URL and operator contact."""
        parts: list[str] = []
        if via_proxy:
            parts.append("via proxy")
        parts.append(f"+{self.proxy_notice_url}")
        contact = (self.contact_email or "").strip()
        if contact:
            parts.append(f"contact: {contact}")
        return f"iett-middle/{self.app_version} ({'; '.join(parts)})"

    def contact_headers(self) -> dict[str, str]:
        """Return RFC 9110 From header when an operator contact email is configured."""
        contact = (self.contact_email or "").strip()
        if contact and "@" in contact and "\r" not in contact and "\n" not in contact:
            return {"From": contact}
        return {}

    def ntcapi_effective_user_agent(self) -> str:
        """Return configured NTCAPI User-Agent override or transparent iett-middle identifier."""
        custom = (self.ntcapi_user_agent or "").strip()
        if custom:
            return custom
        return self.user_agent(via_proxy=False)

    # SOAP Upstream Proxy Pool & Adaptive Routing (Bypasses datacenter geo-blocking safely)
    soap_proxy_urls: str | None = None
    soap_proxy_url: str | None = None
    soap_proxy_max_per_window: int = 45
    soap_proxy_window_seconds: float = 120.0
    soap_proxy_min_interval: float = 2.0
    soap_proxy_max_queue_wait: float = 3.0
    soap_proxy_max_attempts: int = 2
    soap_direct_probe_interval: float = 3600.0

    @property
    def effective_soap_proxy_urls(self) -> list[str]:
        """Resolve list of SOAP proxy URLs from CLI arguments or environment variables."""
        raw: str | None = None
        for i, arg in enumerate(sys.argv):
            for prefix in ("--soap-proxy-urls=", "--soap-proxy-url=", "--soap-proxy="):
                if arg.startswith(prefix):
                    raw = arg.split("=", 1)[1].strip()
                    break
            if raw is not None:
                break
            if arg in ("--soap-proxy-urls", "--soap-proxy-url", "--soap-proxy") and i + 1 < len(
                sys.argv
            ):
                raw = sys.argv[i + 1].strip()
                break

        if raw is None:
            raw = self.soap_proxy_urls or self.soap_proxy_url

        if not raw:
            return []

        tokens = re.split(r"[,;\s]+", raw.strip())
        return [t.strip() for t in tokens if t.strip()]

    @property
    def effective_soap_proxy_url(self) -> str | None:
        """Backward-compatible single proxy URL accessor."""
        urls = self.effective_soap_proxy_urls
        return urls[0] if urls else None


settings = Settings()
