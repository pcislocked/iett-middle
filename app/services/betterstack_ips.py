"""Continuously refreshed Better Stack Uptime probe IP allowlist for health endpoints.

Fetches `https://incidents.betterstack.com/ips-by-cluster.json` at startup and refreshes
periodically in the background so Better Stack health monitors remain exempt from access
restrictions and rate limits even as probe IPs rotate, while unauthorized public IPs are
blocked from health endpoints.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from typing import Any

import aiohttp

from app.config import settings
from app.utils.http import read_bounded_text

logger = logging.getLogger(__name__)

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

# Initial fallback seed captured from https://incidents.betterstack.com/ips-by-cluster.json
# Used only until the first live refresh succeeds; overwritten on every successful refresh.
_SEED_IPS: tuple[str, ...] = (
    # as
    "5.223.56.56",
    "5.223.60.188",
    "5.223.73.226",
    "5.223.75.121",
    "2a01:4ff:2f0:258a::1",
    "2a01:4ff:2f0:1f88::1",
    "2a01:4ff:2f0:1c39::1",
    "2a01:4ff:2f0:3b17::1",
    # au
    "45.79.236.121",
    "172.105.162.156",
    "192.53.169.77",
    "194.195.248.157",
    "2400:8907::2000:2eff:fed6:8631",
    "2400:8907::2000:f7ff:fe54:8db9",
    "2400:8907::2000:d5ff:fecf:a8d3",
    "2400:8907::2000:6fff:fe13:8fcc",
    # eu
    "91.98.38.26",
    "91.99.189.210",
    "168.119.246.194",
    "172.104.157.4",
    "192.46.238.37",
    "195.63.225.173",
    "195.63.225.174",
    "2a01:4f8:c013:3a76::1",
    "2a01:4f8:c014:24d5::1",
    "2a01:7e01::2000:10ff:fe02:7f33",
    "2a01:7e01::2000:19ff:fe99:68f3",
    "2a01:4f8:c014:2649::1",
    "2a0f:1b80:0:51::10a",
    "2a0f:1b80:0:51::10c",
    # us
    "5.161.118.194",
    "5.161.90.230",
    "167.254.229.55",
    "167.254.229.56",
    "172.232.161.24",
    "172.232.176.119",
    "178.156.217.188",
    "178.156.210.11",
    "2600:3c0a::2000:b0ff:feb3:3f09",
    "2600:3c0a::2000:38ff:fef8:e673",
    "2604:2c20:0:20::70",
    "2604:2c20:0:20::71",
    "2a01:4ff:f0:abcd::1",
    "2a01:4ff:f0:4f11::1",
    "2a01:4ff:f0:5a81::1",
    "2a01:4ff:f0:565a::1",
)


def _parse_ip(raw: str | None) -> IPAddress | None:
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    # Handle bracketed IPv6 like "[2a01:...]:1234" or IPv4 "1.2.3.4:1234"
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _build_ip_set(raw_ips: list[str] | tuple[str, ...]) -> frozenset[IPAddress]:
    parsed: set[IPAddress] = set()
    for item in raw_ips:
        ip_obj = _parse_ip(item)
        if ip_obj is not None:
            parsed.add(ip_obj)
    return frozenset(parsed)


def parse_ips_by_cluster(payload: Any) -> frozenset[IPAddress]:
    """Extract all valid IPv4/IPv6 addresses from Better Stack's ips-by-cluster.json payload."""
    if not isinstance(payload, dict):
        return frozenset()
    parsed: set[IPAddress] = set()
    for cluster_ips in payload.values():
        if not isinstance(cluster_ips, list):
            continue
        for raw_ip in cluster_ips:
            ip_obj = _parse_ip(raw_ip)
            if ip_obj is not None:
                parsed.add(ip_obj)
    return frozenset(parsed)


_betterstack_ips: frozenset[IPAddress] = _build_ip_set(_SEED_IPS)
_last_refresh_at: float | None = None
_using_seed: bool = True


def reset_allowlist_for_tests(ips: frozenset[IPAddress] | None = None) -> None:
    """Reset Better Stack IP allowlist state (for unit tests)."""
    global _betterstack_ips, _last_refresh_at, _using_seed  # noqa: PLW0603
    _betterstack_ips = _build_ip_set(_SEED_IPS) if ips is None else ips
    _last_refresh_at = None
    _using_seed = ips is None


def get_betterstack_ips() -> frozenset[IPAddress]:
    return _betterstack_ips


def is_betterstack_ip(client_ip: str | None) -> bool:
    ip_obj = _parse_ip(client_ip)
    if ip_obj is None:
        return False
    return ip_obj in _betterstack_ips


def is_internal_or_private_ip(client_ip: str | None) -> bool:
    ip_obj = _parse_ip(client_ip)
    if ip_obj is None:
        return False
    if ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local:
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return False


def is_health_client_allowed(client_ip: str | None) -> bool:
    """Return True if *client_ip* is allowed to access health endpoints."""
    if not settings.health_restrict_ips:
        return True
    if is_betterstack_ip(client_ip):
        return True
    if settings.health_allow_private_ips and is_internal_or_private_ip(client_ip):
        return True
    return False


async def refresh_betterstack_ips(session: aiohttp.ClientSession) -> bool:
    """Fetch and update the Better Stack IP allowlist from `settings.betterstack_ips_url`."""
    global _betterstack_ips, _last_refresh_at, _using_seed  # noqa: PLW0603
    url = (settings.betterstack_ips_url or "").strip()
    if not url:
        return False
    try:
        async with session.get(
            url,
            timeout=aiohttp.ClientTimeout(total=10.0, connect=4.0, sock_connect=4.0),
        ) as resp:
            if resp.status != 200:
                logger.warning(
                    "Better Stack IP list fetch returned HTTP %s from %s; keeping %d existing IPs",
                    resp.status,
                    url,
                    len(_betterstack_ips),
                )
                return False
            raw_text = await read_bounded_text(resp, max_bytes=256 * 1024)
        parsed_json = json.loads(raw_text)
        fresh_ips = parse_ips_by_cluster(parsed_json)
        if not fresh_ips:
            logger.warning(
                "Better Stack IP list payload contained zero valid IPs; keeping %d existing IPs",
                len(_betterstack_ips),
            )
            return False
        _betterstack_ips = fresh_ips
        _last_refresh_at = time.time()
        _using_seed = False
        logger.info("Refreshed Better Stack IP allowlist: %d probe IPs loaded", len(fresh_ips))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to refresh Better Stack IP allowlist from %s (%s); retaining %d IPs",
            url,
            exc,
            len(_betterstack_ips),
        )
        return False


async def betterstack_ip_refresh_loop(session: aiohttp.ClientSession) -> None:
    """Continuously refresh Better Stack probe IPs at startup and on a periodic schedule."""
    while True:
        ok = await refresh_betterstack_ips(session)
        interval = max(60, int(settings.betterstack_ip_refresh_seconds))
        sleep_for = interval if ok else min(300, interval)
        await asyncio.sleep(sleep_for)
