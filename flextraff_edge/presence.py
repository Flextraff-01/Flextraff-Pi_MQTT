"""
Queue presence on this Pi's approach.

A tag is "present" from its first read until it has not been read for
`timeout` seconds. The count reported to the cloud is the number of present
tags: a standing queue keeps being counted every cycle, a vehicle that drives
through on green disappears after `timeout`, and memory is bounded because
absent tags are pruned.

Raw EPCs never leave the reader thread: they are replaced by a keyed hash
truncated to 16 hex characters, which is also what the logs show. The hash
key is derived from the signing key, so the signing key itself is used only
for message signatures.
"""

import hashlib
import hmac
import threading
import time
from typing import Callable, Dict


def tag_hash(epc: str, key: str) -> str:
    derived = hmac.new(key.encode(), b"flextraff-tag-hash-v1", hashlib.sha256).digest()
    return hmac.new(derived, epc.upper().encode(), hashlib.sha256).hexdigest()[:16]


class ApproachPresence:
    MAX_TAGS = 2000  # hard cap: an approach cannot physically queue more

    def __init__(self, timeout: float, clock: Callable[[], float] = time.monotonic):
        self.timeout = timeout
        self.clock = clock
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def saw(self, tag: str) -> bool:
        """Record a read; return True if the tag was not already present."""
        now = self.clock()
        with self._lock:
            new = tag not in self._seen or now - self._seen[tag] > self.timeout
            self._seen[tag] = now
            if len(self._seen) > self.MAX_TAGS:
                self._prune(now)
            return new

    def count(self) -> int:
        now = self.clock()
        with self._lock:
            self._prune(now)
            return len(self._seen)

    def _prune(self, now: float) -> None:
        stale = [t for t, ts in self._seen.items() if now - ts > self.timeout]
        for t in stale:
            del self._seen[t]
        if len(self._seen) > self.MAX_TAGS:  # still too many: keep the newest
            for t, _ in sorted(self._seen.items(), key=lambda kv: kv[1])[: len(self._seen) - self.MAX_TAGS]:
                del self._seen[t]
