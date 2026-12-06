"""
Edge service entry point for one approach: wires the reader, the presence
counter, the signal controller and the cloud link, then supervises them.

Run with `python -m flextraff_edge` (systemd: deploy/flextraff-edge.service).
"""

import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import Optional

from . import config as config_mod
from .controller import ClockSync, GpioDriver, LogDriver, PlanBook, SignalController
from .link import CloudLink
from .presence import ApproachPresence, tag_hash
from .reader import ReaderWorker

logger = logging.getLogger("flextraff_edge")
STARTED = time.monotonic()


def setup_logging(level: str) -> None:
    """Plain lines; journald adds timestamps and the unit name."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


def sd_notify(message: str) -> None:
    """Minimal systemd notify (READY=1, WATCHDOG=1) without extra dependencies."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address or not hasattr(socket, "AF_UNIX"):
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError:
        pass


class EdgeService:
    def __init__(self, cfg: config_mod.EdgeConfig) -> None:
        self.cfg = cfg
        self.stop = threading.Event()
        self.presence = ApproachPresence(cfg.presence_timeout)
        self.reader = ReaderWorker(cfg.reader, self._on_tag, self.stop)
        self.plans = PlanBook()
        self.clock_sync = ClockSync(required=cfg.require_clock_sync)
        driver = GpioDriver(cfg.pins, cfg.lamp_fault_pin) if cfg.driver == "gpio" else LogDriver(cfg.approach_name)
        self.link = CloudLink(cfg, self.plans, self.count, self.status)
        self.controller = SignalController(
            driver, self.plans, self.clock_sync, self.link.send_count, self.stop,
            bootstrap_interval=cfg.bootstrap_interval,
        )

    def _on_tag(self, epc: str) -> None:
        tag = tag_hash(epc, self.cfg.signing_key)  # raw EPC never stored or logged
        if self.presence.saw(tag):
            logger.debug("new tag %s", tag)

    def count(self) -> Optional[int]:
        """Queue on this approach; None when the reader is down (the backend then uses the static green)."""
        return self.presence.count() if self.reader.healthy else None

    def status(self) -> dict:
        fault = self.controller.fault or ""
        return {
            "state": self.controller.state,
            "signal": self.controller.signal,
            "reader_connected": self.reader.healthy,
            "clock_synced": self.clock_sync.ok(),
            "lamp_fault": "lamp" in fault,
            "fault": fault or None,
            "cycle_start": self.controller.cycle_start,
            "uptime_s": round(time.monotonic() - STARTED, 1),
        }

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())  # just set a flag
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())

        self.controller.start()  # lamp first: it holds RED with no network
        self.reader.start()
        self.link.start()
        sd_notify("READY=1")

        next_beat = 0.0
        last_reported = None
        while not self.stop.wait(1.0):
            now = time.monotonic()
            # Feed the systemd watchdog only while the controller is alive and ticking
            if self.controller.is_alive() and now - self.controller.last_tick < 5:
                sd_notify("WATCHDOG=1")
            state = (self.controller.state, self.reader.healthy, bool(self.controller.fault))
            if self.link.connected and (now >= next_beat or state != last_reported):
                next_beat = now + self.cfg.heartbeat_seconds
                last_reported = state
                self.link.publish_status(online=True)

        logger.info("Shutting down")
        self.controller.join(timeout=10)
        self.reader.join(timeout=5)
        self.link.stop()
        sd_notify("STOPPING=1")
        return 0


def main() -> int:
    cfg = config_mod.load()
    setup_logging(cfg.log_level)
    logger.info("FlexTraff edge %s: junction %s, approach %s (%s), %s", cfg.firmware, cfg.junction_id,
                cfg.approach, cfg.approach_name, cfg.topic_prefix)
    return EdgeService(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
