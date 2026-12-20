"""Immutable external access policy, loaded only at startup."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal, cast
from urllib.parse import unquote

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from starlette.datastructures import MutableHeaders, QueryParams

from app.config import settings
from app.utils.search_normalize import turkish_upper

logger = logging.getLogger(__name__)
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True, slots=True)
class ApiKeyRule:
    id: str
    secret: str = field(repr=False)
    enabled: bool
    expires_at: datetime | None
    rpm: int
    distinct_routes_5m: int
    allowed_routes: frozenset[str]
    allowed_paths: frozenset[str]
    allow_rest: bool
    allow_mcp: bool
    allow_foreign_mcp: bool


@dataclass(frozen=True, slots=True)
class LegacyGraceRule:
    id: str
    enabled: bool
    expires_at: datetime
    deprecation_unix: int
    sunset_http: str
    user_agent_exact: str | None
    user_agent_prefix: str | None
    allowed_cidrs: tuple[_Network, ...]
    allowed_countries: frozenset[str]
    allowed_routes: frozenset[str]
    allowed_paths: frozenset[str]
    rpm: int
    distinct_routes_5m: int


@dataclass(frozen=True, slots=True)
class ExternalPolicy:
    configured: bool
    loaded_ok: bool
    api_keys: tuple[ApiKeyRule, ...]
    legacy_grace_rules: tuple[LegacyGraceRule, ...]


@dataclass(frozen=True, slots=True)
class ExternalPrincipal:
    principal_id: str
    auth_mode: Literal["api_key", "legacy_grace"]
    rule_id: str
    rpm: int
    distinct_routes_5m: int
    allowed_routes: frozenset[str]
    allowed_paths: frozenset[str]
    allow_rest: bool
    allow_mcp: bool
    allow_foreign_mcp: bool
    deprecation_unix: int | None = None
    sunset_http: str | None = None


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("Expected UTC timestamp")
    return value.astimezone(UTC)


_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Date = Annotated[datetime, AfterValidator(_utc)]
_Quota = Annotated[int, Field(gt=0, le=10_000)]
_Country = Annotated[str, StringConstraints(pattern="^[a-zA-Z]{2}$", to_upper=True)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Rule(_Input):
    id: _Text
    enabled: bool = True
    rpm: _Quota
    distinct_routes_5m: _Quota
    allowed_routes: frozenset[Annotated[_Text, AfterValidator(turkish_upper)]] = frozenset()
    allowed_paths: frozenset[_Text] = frozenset()


class _Key(_Rule):
    secret: str = Field(min_length=1, repr=False)
    expires_at: _Date | None = None
    allowed_surfaces: frozenset[Literal["rest", "mcp"]] | None = None
    allow_rest: bool = True
    allow_mcp: bool = True
    allow_foreign_mcp: bool = False

    def build(self) -> ApiKeyRule:
        if self.secret.strip() != self.secret:
            raise ValueError("Invalid credential")
        surfaces = self.allowed_surfaces
        return ApiKeyRule(
            self.id,
            self.secret,
            self.enabled,
            self.expires_at,
            self.rpm,
            self.distinct_routes_5m,
            self.allowed_routes,
            self.allowed_paths,
            self.allow_rest and (surfaces is None or "rest" in surfaces),
            self.allow_mcp and (surfaces is None or "mcp" in surfaces),
            self.allow_foreign_mcp,
        )


class _Grace(_Rule):
    expires_at: _Date
    deprecated_at: _Date | None = None
    user_agent_exact: _Text | None = None
    user_agent_prefix: _Text | None = None
    allowed_cidrs: tuple[_Text, ...] = ()
    allowed_countries: frozenset[_Country] = frozenset()

    def build(self) -> LegacyGraceRule:
        networks = tuple(ipaddress.ip_network(cidr) for cidr in self.allowed_cidrs)
        if any(net.prefixlen == 0 for net in networks):
            raise ValueError("Legacy grace forbids wildcard CIDRs")
        has_ua = bool(self.user_agent_exact or self.user_agent_prefix)
        has_net = bool(networks)
        has_geo = bool(self.allowed_countries)
        has_scope = bool(self.allowed_routes or self.allowed_paths)
        # Require conjunctive multi-signal matching: verified network/geo constraint plus
        # an independent client identifier (UA) or narrow route/path scope alongside CIDR.
        if not (has_net or has_geo):
            raise ValueError("Legacy grace requires a network or country constraint")
        if has_ua:
            pass
        elif not (has_net and has_scope):
            raise ValueError(
                "Legacy grace without User-Agent requires both CIDR and route/path scope"
            )
        deprecated = self.deprecated_at or min(datetime.now(UTC), self.expires_at)
        if deprecated > self.expires_at:
            raise ValueError("Deprecation after sunset")
        return LegacyGraceRule(
            self.id,
            self.enabled,
            self.expires_at,
            int(deprecated.timestamp()),
            format_datetime(self.expires_at, usegmt=True),
            self.user_agent_exact,
            self.user_agent_prefix,
            networks,
            self.allowed_countries,
            self.allowed_routes,
            self.allowed_paths,
            self.rpm,
            self.distinct_routes_5m,
        )


class _File(_Input):
    version: int = Field(default=1, ge=1, le=1)
    api_keys: tuple[_Key, ...] = ()
    legacy_grace_rules: tuple[_Grace, ...] = ()


def load_external_policy_file(path: str) -> ExternalPolicy:
    raw = Path(path).read_bytes()
    try:
        data = _File.model_validate_json(raw)
        rules = (*data.api_keys, *data.legacy_grace_rules)
        if len({r.id for r in rules}) != len(rules) or len(
            {k.secret for k in data.api_keys}
        ) != len(data.api_keys):
            raise ValueError("Duplicate rule or credential")
        return ExternalPolicy(
            True,
            True,
            tuple(k.build() for k in data.api_keys),
            tuple(g.build() for g in data.legacy_grace_rules),
        )
    except ValueError:
        raise ValueError("Invalid external policy") from None


_EMPTY = ExternalPolicy(False, True, (), ())
_policy = _EMPTY
_ephemeral_salt = os.urandom(32)


def init_external_policy() -> ExternalPolicy:
    global _policy
    path = (settings.external_policy_file or "").strip()
    try:
        _policy = load_external_policy_file(path) if path else _EMPTY
    except (OSError, ValueError, OverflowError):
        logger.error("External policy unavailable or invalid. Protected external access denied.")
        _policy = ExternalPolicy(True, False, (), ())
    return _policy


def get_external_policy() -> ExternalPolicy:
    return _policy


def set_external_policy_for_tests(policy: ExternalPolicy | None) -> None:
    global _policy
    _policy = policy or _EMPTY


_BATCH = "/v1/routes/announcements/batch"
_REST_PATH = re.compile(
    r"/v1/(?:time|policy|garages|traffic/index|announcements/(?:global|official)"
    r"|stops/[^/]+(?:/(?:info|routes|arrivals|announcements))?"
    r"|routes/[^/]+(?:/(?:info|buses|stops|schedule|announcements))?"
    r"|fleet/(?!refresh(?:/|$))[^/]+(?:/detail)?)"
)


def extract_canonical_routes_from_path(
    path: str, query_params: Mapping[str, str]
) -> tuple[str, ...]:
    path = unquote(path)
    if path == _BATCH:
        codes = unquote(query_params.get("routes", "")).split(",")
    elif path.startswith("/v1/routes/") and path != "/v1/routes/search":
        codes = [path.split("/")[3]]
    else:
        return ()
    return tuple(turkish_upper(code.strip()) for code in codes if code.strip())


def is_external_rest_path_allowed(method: str, path: str, query_params: Mapping[str, str]) -> bool:
    force = (
        cast(QueryParams, query_params).getlist("force")
        if isinstance(query_params, QueryParams)
        else [query_params.get("force", "")]
    )
    if method != "GET" or any(
        v.strip().lower() in {"1", "true", "yes", "on", "t", "y"} for v in force
    ):
        return False
    path = unquote(path)
    if any(part in {".", ".."} or not part.strip() for part in path.split("/")[1:]):
        return False
    if path == _BATCH:
        return 1 <= len(extract_canonical_routes_from_path(path, query_params)) <= 10
    return bool(_REST_PATH.fullmatch(path))


def is_path_allowed_for_principal(
    principal: ExternalPrincipal, path: str, routes: tuple[str, ...]
) -> bool:
    return (
        not principal.allowed_paths
        or any(fnmatchcase(unquote(path), p) for p in principal.allowed_paths)
    ) and (not principal.allowed_routes or principal.allowed_routes.issuperset(routes))


def resolve_external_auth(
    request: Request,
    *,
    client_ip: str,
    country: str,
    transport: Literal["rest", "mcp"],
    now_utc: datetime | None = None,
) -> tuple[ExternalPrincipal | None, int | None]:
    policy = get_external_policy()
    now = now_utc or datetime.now(UTC)
    keys = request.headers.getlist("x-api-key")
    if keys:
        if len(keys) == 1 and policy.loaded_ok:
            supplied = keys[0].encode()
            for rule in policy.api_keys:
                if not hmac.compare_digest(supplied, rule.secret.encode()):
                    continue
                if (
                    rule.enabled
                    and (rule.expires_at is None or now < rule.expires_at)
                    and (rule.allow_rest if transport == "rest" else rule.allow_mcp)
                ):
                    return ExternalPrincipal(
                        f"key:{rule.id}",
                        "api_key",
                        rule.id,
                        rule.rpm,
                        rule.distinct_routes_5m,
                        rule.allowed_routes,
                        rule.allowed_paths,
                        rule.allow_rest,
                        rule.allow_mcp,
                        rule.allow_foreign_mcp,
                    ), None
                break
        return None, 403 if check_auth_failure_allowed(client_ip) else 429
    if transport == "mcp":
        return None, None
    if settings.allow_legacy_known_consumers and policy.loaded_ok:
        ua = request.headers.get("user-agent", "")
        path = request.url.path
        routes = extract_canonical_routes_from_path(path, request.query_params)
        try:
            address = ipaddress.ip_address(client_ip)
        except ValueError:
            address = None
        for rule in policy.legacy_grace_rules:
            if (
                not rule.enabled
                or now >= rule.expires_at
                or (rule.user_agent_exact and ua != rule.user_agent_exact)
                or (rule.user_agent_prefix and not ua.startswith(rule.user_agent_prefix))
                or (rule.allowed_countries and country not in rule.allowed_countries)
                or (
                    rule.allowed_cidrs
                    and (address is None or not any(address in net for net in rule.allowed_cidrs))
                )
            ):
                continue
            principal = ExternalPrincipal(
                f"grace:{rule.id}",
                "legacy_grace",
                rule.id,
                rule.rpm,
                rule.distinct_routes_5m,
                rule.allowed_routes,
                rule.allowed_paths,
                True,
                False,
                False,
                rule.deprecation_unix,
                rule.sunset_http,
            )
            if is_path_allowed_for_principal(principal, path, routes):
                return principal, None
    return None, 403


_Buckets = OrderedDict[tuple[str, str], deque[float]]
_principals, _anonymous, _pools, _failures = _Buckets(), _Buckets(), _Buckets(), _Buckets()
_lock = Lock()


def reset_external_policy_state() -> None:
    from app.deps import reset_route_cardinality_tracker

    set_external_policy_for_tests(None)
    reset_route_cardinality_tracker()
    with _lock:
        for tracker in (_principals, _anonymous, _pools, _failures):
            tracker.clear()


def _charge(tracker: _Buckets, key: tuple[str, str], limit: int, window: float) -> bool:
    with _lock:
        now = time.monotonic()
        if key not in tracker:
            if len(tracker) >= 4096:
                tracker.popitem(last=False)
            tracker[key] = deque()
        tracker.move_to_end(key)
        events = tracker[key]
        while events and events[0] <= now - window:
            events.popleft()
        if len(events) >= limit:
            return False
        events.append(now)
        return True


def check_principal_rpm(principal_id: str, limit: int, window_seconds: float = 60.0) -> bool:
    return _charge(_principals, ("", principal_id), limit, window_seconds)


def check_principal_control_rpm(
    principal_id: str, limit: int, window_seconds: float = 60.0
) -> bool:
    return _charge(_principals, ("mcp_control", principal_id), limit, window_seconds)


def check_anonymous_rpm(
    bucket: str, client_ip: str, limit: int, window_seconds: float = 60.0
) -> bool:
    return _charge(_anonymous, (bucket, client_ip), limit, window_seconds)


def check_global_pool_rpm(pool_name: str, limit: int, window_seconds: float = 60.0) -> bool:
    return _charge(_pools, ("", pool_name), limit, window_seconds)


def check_auth_failure_allowed(client_ip: str) -> bool:
    return _charge(_failures, ("", client_ip), settings.external_auth_fail_limit_per_min, 60.0)


def _link(rel: str) -> str:
    return f'<{settings.external_public_base_url.rstrip("/")}/llms.txt>; rel="{rel}"'


def build_generic_403_response() -> JSONResponse:
    base = settings.external_public_base_url.rstrip("/")
    contact = (settings.contact_email or "admin@pcislocked.net").strip()
    return JSONResponse(
        {
            "detail": "Forbidden",
            "error": "access_denied",
            "message": (
                "External REST API access requires a valid X-API-Key header. "
                "Do not retry automatically in a loop."
            ),
            "mcp_endpoint": f"{base}/mcp",
            "llms_txt": f"{base}/llms.txt",
            "policy_url": f"{base}/v1/policy",
            "contact": contact,
            "agent_guidance": (
                "For conversational Istanbul transit queries, use the public rate-limited "
                "Streamable HTTP MCP endpoint (/mcp). For low-volume application integrations, "
                f"request a scoped X-API-Key via {contact}. Bulk route scraping is prohibited."
            ),
        },
        status_code=403,
        headers={"Cache-Control": "no-store", "Link": _link("describedby")},
    )


def build_rate_limit_429_response(
    retry_after: int = 60, message: str = "Too Many Requests"
) -> JSONResponse:
    base = settings.external_public_base_url.rstrip("/")
    return JSONResponse(
        {
            "detail": message,
            "error": "rate_limit_exceeded",
            "retry_after_seconds": retry_after,
            "llms_txt": f"{base}/llms.txt",
            "agent_guidance": (
                f"Rate limit exceeded. Wait at least {retry_after} seconds before retrying; "
                "do not poll or retry in a tight loop."
            ),
        },
        status_code=429,
        headers={
            "Cache-Control": "no-store",
            "Retry-After": str(retry_after),
            "Link": _link("describedby"),
        },
    )


def apply_legacy_deprecation_headers(headers: MutableHeaders, principal: ExternalPrincipal) -> None:
    if principal.deprecation_unix is not None and principal.sunset_http:
        base = settings.external_public_base_url.rstrip("/")
        contact = (settings.contact_email or "admin@pcislocked.net").strip()
        headers["Deprecation"] = f"@{principal.deprecation_unix}"
        headers["Sunset"] = principal.sunset_http
        headers.append("Link", _link("deprecation"))
        headers["X-IETT-Notice"] = (
            f"Legacy keyless access is deprecated and ends at Sunset. "
            f"Request a free scoped X-API-Key via {contact} or read {base}/llms.txt."
        )


def pseudonymize_ip(client_ip: str) -> str:
    raw_salt = (settings.external_log_pseudonym_salt or "").encode("utf-8") or _ephemeral_salt
    digest_salt = hashlib.sha256(raw_salt).digest()[:16]
    return hashlib.blake2b(client_ip.encode("utf-8"), salt=digest_salt, digest_size=6).hexdigest()
