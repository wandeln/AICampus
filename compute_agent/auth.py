"""
HMAC op tokens: every request from AICampus carries a short-lived token
(payload {task_id, student_id, op, exp=60s} + HMAC-SHA256 signature).

Format: <base64url(payload)>.<base64url(signature)>
The agent verifies signature + expiry and checks the expected `op` (scope)
per endpoint, e.g. "ws:ws-1-2-3" or "task:1:7".

Additionally: the agent only binds to 127.0.0.1 — without a valid token
the network path is not enough, without a tunnel nobody reaches the port.
"""

import base64
import hashlib
import hmac
import json
import logging
import time

from fastapi import Header, HTTPException, Request

from . import config

logger = logging.getLogger("compute_agent")
_WARNED_NO_KEY = False


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(key: str, op: str, task_id: int | None = None,
               student_id: int | None = None, ttl: int = 60) -> str:
    """Sign token (used on the AICampus side in compute_client;
    defined here so both sides have the exact same logic)."""
    payload = {"op": op, "task_id": task_id, "student_id": student_id,
               "exp": int(time.time()) + ttl}
    raw = _b64e(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    sig = hmac.new(key.encode(), raw.encode(), hashlib.sha256).digest()
    return f"{raw}.{_b64e(sig)}"


def verify_token_raw(token: str | None) -> dict:
    """Verify token (signature + expiry) WITHOUT a request object.

    Shared by the FastAPI dependency and the WS/preview code
    (which have no header mechanism). Raises ValueError on a
    missing/defective/invalid/expired token.
    """
    global _WARNED_NO_KEY
    if not config.AGENT_KEY:
        if not _WARNED_NO_KEY:
            logger.warning(
                "AGENT_KEY empty — auth disabled (development only)!")
            _WARNED_NO_KEY = True
        return {"op": "*", "task_id": None, "student_id": None}
    if not token or token.count(".") != 1:
        raise ValueError("Token fehlt oder defekt")
    raw, sig = token.split(".")
    try:
        expected = hmac.new(config.AGENT_KEY.encode(), raw.encode(),
                            hashlib.sha256).digest()
        if not hmac.compare_digest(_b64d(sig), expected):
            raise ValueError
        payload = json.loads(_b64d(raw))
    except Exception:
        raise ValueError("Token-Signatur ungültig") from None
    if time.time() > float(payload.get("exp", 0)):
        raise ValueError("Token abgelaufen")
    return payload


def verify_token_with_key(token: str | None, key: str) -> dict | None:
    """Verify token against an EXPLICIT key (signature + expiry).

    For the AICampus side: there the agent callback arrives with the key of the
    respective engine — since the engine is not known, every
    registered engine key is tried once. None = invalid/expired.
    """
    if not token or not key or token.count(".") != 1:
        return None
    raw, sig = token.split(".")
    try:
        expected = hmac.new(key.encode(), raw.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64d(sig), expected):
            return None
        payload = json.loads(_b64d(raw))
    except Exception:
        return None
    if time.time() > float(payload.get("exp", 0)):
        return None
    return payload


def verify_token(request: Request,
                 token: str | None = Header(default=None, alias="X-Agent-Token")):
    """FastAPI dependency: returns the verified payload dict."""
    try:
        return verify_token_raw(token)
    except ValueError:
        raise HTTPException(status_code=401, detail="Token fehlt oder ungültig")


def require_op(payload: dict, op: str) -> None:
    """Scope check: the token may only be valid for exactly this operation."""
    if payload.get("op") not in ("*", op):
        raise HTTPException(status_code=403, detail="Token-Scope passt nicht")
