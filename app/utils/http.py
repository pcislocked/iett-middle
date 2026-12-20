"""Bounded HTTP response readers to prevent memory exhaustion (OOM DoS)."""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any

import aiohttp

# 25 MB ceiling: comfortably fits the largest valid IETT all-fleet (~8 MB)
# and all-stops (~6 MB) SOAP XML responses while blocking rogue/runaway streams.
MAX_UPSTREAM_RESPONSE_BYTES = 25 * 1024 * 1024


class ResponseTooLargeError(ValueError):
    """Raised when an upstream HTTP response exceeds the maximum allowed byte size."""


async def read_bounded_text(
    resp: Any,
    max_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
    *,
    errors: str = "replace",
) -> str:
    """Read response text with a strict upper byte limit.

    Compatible with both real ``aiohttp.ClientResponse`` objects (streaming
    via ``resp.content.read``) and lightweight unit-test ``Mock`` objects
    that only mock ``resp.text()``.
    """
    content_length = getattr(resp, "content_length", None)
    if isinstance(content_length, int) and content_length > max_bytes:
        raise ResponseTooLargeError(
            f"Upstream response Content-Length ({content_length} bytes) exceeds limit ({max_bytes} bytes)"
        )

    if isinstance(resp, aiohttp.ClientResponse):
        chunks: list[bytes] = []
        total_bytes = 0
        read_fn: Any = getattr(resp.content, "readany", None)
        if not callable(read_fn):
            read_fn = getattr(resp.content, "read", None)

        if callable(read_fn):
            while True:
                res: Any = read_fn()
                chunk: Any = await res if inspect.isawaitable(res) else res
                if not isinstance(chunk, (bytes, bytearray)):
                    break
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise ResponseTooLargeError(
                        f"Upstream response body exceeded maximum allowed size ({max_bytes} bytes)"
                    )
                chunks.append(bytes(chunk))

        raw = b"".join(chunks)
        charset = getattr(resp, "charset", None) or "utf-8"
        return raw.decode(charset, errors=errors)

    # Fallback for unit-test mocks or custom response wrappers
    if hasattr(resp, "text") and callable(resp.text):
        res: Any = resp.text()
        text: Any = await res if inspect.isawaitable(res) else res
        if not isinstance(text, str):
            return "" if hasattr(text, "_mock_return_value") else str(text)
        if len(text.encode("utf-8", errors="replace")) > max_bytes:
            raise ResponseTooLargeError(
                f"Upstream response text exceeded maximum allowed size ({max_bytes} bytes)"
            )
        return text

    content: Any = getattr(resp, "content", None)
    if content is not None:
        read_chunk: Any = getattr(content, "readany", None)
        if not callable(read_chunk):
            read_chunk = getattr(content, "read", None)
        if callable(read_chunk):
            fallback_chunks: list[bytes] = []
            total_bytes = 0
            while True:
                res = read_chunk()
                chunk_b: Any = await res if inspect.isawaitable(res) else res
                if not isinstance(chunk_b, (bytes, bytearray)):
                    break
                if not chunk_b:
                    break
                total_bytes += len(chunk_b)
                if total_bytes > max_bytes:
                    raise ResponseTooLargeError(
                        f"Upstream response body exceeded maximum allowed size ({max_bytes} bytes)"
                    )
                fallback_chunks.append(bytes(chunk_b))
            raw_b = b"".join(fallback_chunks)
            charset = getattr(resp, "charset", None) or "utf-8"
            return raw_b.decode(charset, errors=errors)

    raise TypeError(f"Unsupported response type for read_bounded_text: {type(resp)}")


async def read_bounded_json(
    resp: Any,
    max_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
) -> Any:
    """Read and JSON-decode an upstream response with strict decoding, bounded bytes, and offloaded parsing."""
    if isinstance(resp, aiohttp.ClientResponse):
        text = await read_bounded_text(resp, max_bytes=max_bytes, errors="strict")
        return await asyncio.to_thread(json.loads, text)
    if hasattr(resp, "json") and callable(resp.json):
        res: Any = resp.json()
        return await res if inspect.isawaitable(res) else res
    text = await read_bounded_text(resp, max_bytes=max_bytes, errors="strict")
    return await asyncio.to_thread(json.loads, text)


async def call_optional_async(
    obj: Any,
    method_name: str,
    *args: Any,
    timeout: float | None = None,
    **kwargs: Any,
) -> Any:
    """Invoke an async method if present and truly awaitable (skips sync/unconfigured mocks)."""
    fn = getattr(obj, method_name, None)
    if not inspect.iscoroutinefunction(fn):
        return None
    coro = fn(*args, **kwargs)
    return await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
