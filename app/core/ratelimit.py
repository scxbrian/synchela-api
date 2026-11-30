"""Lightweight sliding-window rate limiter for auth and ingest endpoints."""

from __future__ import annotations

import os
import threading
import time
from collections import deque

from fastapi import Request

from app.core.errors import TooManyRequests

_LOCK = threading.Lock()
_BUCKETS: dict[str, deque[float]] = {}


def reset_rate_limits() -> None:
    """Clear all rate-limit buckets (used by tests)."""
    with _LOCK:
        _BUCKETS.clear()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def rate_limit(bucket: str, max_requests: int, window_seconds: int):
    """FastAPI dependency enforcing `max_requests` per `window_seconds` per client IP."""

    def _dependency(request: Request) -> None:
        if os.getenv("PYTEST_CURRENT_TEST") and request.headers.get("x-enforce-rate-limit") != "1":
            return

        now = time.monotonic()
        cutoff = now - window_seconds
        key = f"{bucket}:{_client_ip(request)}"

        with _LOCK:
            q = _BUCKETS.get(key)
            if q is None:
                q = deque()
                _BUCKETS[key] = q
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= max_requests:
                raise TooManyRequests("Too many requests. Please wait a moment and try again.")
            q.append(now)

    return _dependency