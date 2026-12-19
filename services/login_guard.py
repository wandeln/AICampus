"""Login protection: failed-attempt limit + login logging.

In-memory (uvicorn runs single-process; a restart resets the counters —
acceptable). Only FAILED attempts count; generous per IP, because whole lecture halls
sit behind the same university NAT IP.
"""

import logging
import time
from collections import deque

logger = logging.getLogger(__name__)

WINDOW_S = 15 * 60
MAX_FAILS_PER_USER = 5
MAX_FAILS_PER_IP = 50

_fails: dict[str, deque] = {}


def client_ip(request) -> str:
    """Real client IP. Behind Docker port mapping uvicorn only sees the
    gateway IP (same for everyone) → X-Real-IP from nginx. Trustworthy,
    because port 8000 is bound to 127.0.0.1 only (only nginx can reach it)."""
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


def _keys(request, username: str) -> list[tuple[str, int]]:
    return [(f"u:{username.strip().lower()}", MAX_FAILS_PER_USER),
            (f"ip:{client_ip(request)}", MAX_FAILS_PER_IP)]


def _recent(key: str, now: float) -> deque:
    q = _fails.get(key, deque())
    while q and q[0] <= now - WINDOW_S:
        q.popleft()
    return q


def retry_after(request, username: str) -> int:
    """Seconds until the next allowed attempt (0 = allowed)."""
    now = time.time()
    wait = 0
    for key, limit in _keys(request, username):
        q = _recent(key, now)
        if len(q) >= limit:
            wait = max(wait, int(q[0] + WINDOW_S - now) + 1)
    if wait:
        logger.warning("[Login] BLOCKED user=%r ip=%s (%ss)", username, client_ip(request), wait)
    return wait


def record(request, username: str, success: bool) -> None:
    """Log login result (forensics) and count failed attempts."""
    logger.info("[Login] %s user=%r ip=%s", "OK" if success else "FAIL", username, client_ip(request))
    keys = _keys(request, username)
    if success:
        _fails.pop(keys[0][0], None)
        return
    now = time.time()
    for key, _ in keys:
        _fails.setdefault(key, deque()).append(now)
    if len(_fails) > 10000:  # bound memory: clean up expired entries
        for key in list(_fails):
            if not _recent(key, now):
                del _fails[key]
