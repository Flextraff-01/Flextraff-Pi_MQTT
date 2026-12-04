"""
FlexTraff edge <-> cloud MQTT protocol v1 (see docs/MQTT_PROTOCOL.md).

Signing must stay byte-for-byte compatible with the backend's
app/services/mqtt_protocol.py: HMAC-SHA256 over the canonical JSON of the
message without `sig` (keys sorted, no whitespace, UTF-8).
"""

import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional

PROTOCOL_VERSION = 1
NUM_LANES = 4
MIN_GREEN, MAX_GREEN = 5, 180
MIN_YELLOW, MAX_YELLOW = 3, 10


def topic(prefix: str, junction_id: int, kind: str) -> str:
    return f"{prefix}/junction/{junction_id}/{kind}"


def canonical(message: Dict[str, Any]) -> bytes:
    body = {k: v for k, v in message.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign(message: Dict[str, Any], key: str) -> Dict[str, Any]:
    signed = dict(message)
    signed["sig"] = hmac.new(key.encode(), canonical(message), hashlib.sha256).hexdigest()
    return signed


def verify(message: Dict[str, Any], key: str) -> bool:
    sig = message.get("sig")
    if not key or not isinstance(sig, str):
        return False
    expected = hmac.new(key.encode(), canonical(message), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def _valid_greens(values: Any) -> Optional[List[int]]:
    if not isinstance(values, list) or len(values) != NUM_LANES:
        return None
    out = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, int) or not (MIN_GREEN <= v <= MAX_GREEN):
            return None
        out.append(v)
    return out


def validate_plan(message: Dict[str, Any], junction_id: int, key: str) -> Optional[Dict[str, Any]]:
    """Return a normalised plan if the message is authentic and sane, else None (E4)."""
    if not isinstance(message, dict) or message.get("v") != PROTOCOL_VERSION:
        return None
    if message.get("junction_id") != junction_id or not verify(message, key):
        return None
    greens = _valid_greens(message.get("green_times"))
    yellow = message.get("yellow_time")
    if greens is None or not isinstance(yellow, int) or not (MIN_YELLOW <= yellow <= MAX_YELLOW):
        return None
    issued, expires = message.get("issued_at"), message.get("expires_at")
    if not isinstance(issued, (int, float)) or not isinstance(expires, (int, float)) or expires <= issued:
        return None
    all_red = message.get("all_red_time", 2)
    if not isinstance(all_red, int) or not (1 <= all_red <= 5):
        return None

    fallback = None
    fb = message.get("fallback") or {}
    fb_greens = _valid_greens(fb.get("green_times"))
    fb_yellow = fb.get("yellow_time")
    if fb_greens and isinstance(fb_yellow, int) and MIN_YELLOW <= fb_yellow <= MAX_YELLOW:
        fallback = {"green_times": fb_greens, "yellow_time": fb_yellow}

    return {
        "mode": message.get("mode", "adaptive"),
        "request_id": message.get("request_id"),
        "green_times": greens,
        "yellow_time": yellow,
        "all_red_time": all_red,
        "issued_at": float(issued),
        "ttl": float(expires - issued),
        "fallback": fallback,
    }
