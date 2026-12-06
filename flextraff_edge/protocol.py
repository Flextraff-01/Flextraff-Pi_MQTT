"""
FlexTraff edge <-> cloud MQTT protocol v2 (see docs/MQTT_PROTOCOL.md).

One Raspberry Pi per approach. Each Pi publishes only its own queue count and
receives only its own slot in the junction's cycle.

Signing must stay byte-for-byte compatible with the backend's
app/services/mqtt_protocol.py: HMAC-SHA256 over the canonical JSON of the
message without `sig` (keys sorted, no whitespace, UTF-8).
"""

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

PROTOCOL_VERSION = 2
NUM_APPROACHES = 4
MIN_GREEN, MAX_GREEN = 5, 180
MIN_YELLOW, MAX_YELLOW = 3, 10
MIN_ALL_RED, MAX_ALL_RED = 1, 5
MAX_COUNT = 500
MAX_PLAN_LEAD_SECS = 600      # a plan may be issued at most this far ahead of its cycle
MAX_ISSUE_SKEW_SECS = 5       # a plan for an upcoming cycle older than this on arrival is rejected
MAX_CLOCK_BEHIND_SECS = 1.0   # local clock this far behind the backend's issued_at = clock fault


def topic(prefix: str, junction_id: int, approach: int, kind: str) -> str:
    return f"{prefix}/junction/{junction_id}/approach/{approach}/{kind}"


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


@dataclass(frozen=True)
class Plan:
    """This approach's slot in one cycle. All times are wall-clock epoch seconds."""

    cycle_start: float
    cycle_time: float
    green_start: float     # offset of this approach's green from cycle_start
    green_time: int
    yellow_time: int
    all_red_time: int
    count_at: float        # offset from cycle_start at which every Pi sends its count
    mode: str
    issued_at: float

    @property
    def cycle_end(self) -> float:
        return self.cycle_start + self.cycle_time

    @property
    def green_on(self) -> float:
        return self.cycle_start + self.green_start

    @property
    def yellow_on(self) -> float:
        return self.green_on + self.green_time

    @property
    def red_on(self) -> float:
        return self.yellow_on + self.yellow_time

    @property
    def count_time(self) -> float:
        return self.cycle_start + self.count_at


def _int_in(value: Any, low: int, high: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= high):
        return None
    return value


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def validate_plan(message: Any, junction_id: int, approach: int, key: str, now: float) -> Optional[Plan]:
    """Return the plan if the message is authentic, for this Pi, consistent and current; else None."""
    if not isinstance(message, dict) or message.get("v") != PROTOCOL_VERSION:
        return None
    if message.get("junction_id") != junction_id or message.get("approach") != approach:
        return None
    if not verify(message, key):
        return None

    green = _int_in(message.get("green_time"), MIN_GREEN, MAX_GREEN)
    yellow = _int_in(message.get("yellow_time"), MIN_YELLOW, MAX_YELLOW)
    all_red = _int_in(message.get("all_red_time"), MIN_ALL_RED, MAX_ALL_RED)
    start, cycle_time = _num(message.get("cycle_start")), _num(message.get("cycle_time"))
    green_start, count_at = _num(message.get("green_start")), _num(message.get("count_at"))
    issued, expires = _num(message.get("issued_at")), _num(message.get("expires_at"))
    if None in (green, yellow, all_red, start, cycle_time, green_start, count_at, issued, expires):
        return None

    # The slot must fit inside the cycle and be followed by at least the all-red clearance.
    if cycle_time <= 0 or green_start < 0 or green_start + green + yellow + all_red > cycle_time + 1e-6:
        return None
    if not (0 <= count_at < cycle_time) or expires != start + cycle_time:
        return None
    # Wall-clock checks. A plan for an upcoming cycle arrives moments after it is
    # issued, so `now - issued` is the delivery delay: negative means this Pi's
    # clock is behind the backend's, very large means it is ahead or the plan sat
    # in a queue. Either way the Pi must not run it. (A retained plan for the
    # running cycle, received after a reboot, is older by design.)
    if now < start and not (-MAX_CLOCK_BEHIND_SECS <= now - issued <= MAX_ISSUE_SKEW_SECS):
        return None
    # The plan must not be stale (a retained or queued plan from an earlier outage).
    if now >= expires or start - now > MAX_PLAN_LEAD_SECS:
        return None

    return Plan(
        cycle_start=start, cycle_time=cycle_time, green_start=green_start, green_time=green,
        yellow_time=yellow, all_red_time=all_red, count_at=count_at,
        mode=str(message.get("mode", "adaptive")), issued_at=issued,
    )


def count_request(
    *, junction_id: int, approach: int, device_id: str, request_id: str, seq: int, ts: float,
    count: Optional[int], next_cycle_start: Optional[float], key: str,
) -> Dict[str, Any]:
    """Signed count from this approach. `count` None = reader down; `next_cycle_start` None = no schedule yet."""
    return sign({
        "v": PROTOCOL_VERSION, "junction_id": junction_id, "approach": approach, "device_id": device_id,
        "request_id": request_id, "seq": seq, "ts": ts, "count": count, "next_cycle_start": next_cycle_start,
    }, key)
