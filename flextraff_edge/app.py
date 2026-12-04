"""
Edge service entry point: wires readers, presence counters, the phase
controller and the cloud link, then supervises them (E15, E16, E17, E18).

Run with `python -m flextraff_edge` (systemd: deploy/flextraff-edge.service).
"""

import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import List, Optional

from . import config as config_mod
from .controller import GpioDriver, LogDriver, PhaseController, PlanStore
from .link import CloudLink
from .presence import ApproachPresence, tag_hash
from .reader import ReaderWorker

logger = logging.getLogger("flextraff_edge")
STARTED = time.monotonic()


def setup_logging(level: str) -> None:
    """Plain lines without emojis; journald adds timestamps and the unit name."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


def sd_notify(message: str) -> None:
    """Minimal systemd notify (READY=1, WATCHDOG=1) without extra dependencies."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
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
        self.presence = {lane: ApproachPresence(cfg.presence_timeout) for lane in (1, 2, 3, 4)}
        self.readers = [ReaderWorker(r, self._tag_handler(r.lane), self.stop) for r in cfg.readers]
        self.plans = PlanStore(cfg.fallback_green, cfg.fallback_yellow, cfg.all_red_seconds, cfg.state_dir)
        driver = GpioDriver(cfg.pins, cfg.lamp_fault_pin) if cfg.driver == "gpio" else LogDriver()
        self.link = CloudLink(cfg, self.plans, self.status)
        self.controller = PhaseController(
            driver, self.plans, on_phase_change=self.request_plan, stop=self.stop, plan_wait=cfg.plan_wait_seconds,
        )

    def _tag_handler(self, lane: int):
        def handle(epc: str) -> None:
            tag = tag_hash(epc, self.cfg.signing_key)  # raw EPC never stored or logged (E19)
            if self.presence[lane].saw(tag):
                logger.debug("lane %s new tag %s", lane, tag)
        return handle

    def lane_counts(self) -> List[Optional[int]]:
        """Queue snapshot per approach; None where no connected reader covers it (E1: no fake lanes)."""
        counts: List[Optional[int]] = []
        for lane in (1, 2, 3, 4):
            workers = [w for w in self.readers if w.cfg.lane == lane]
            counts.append(self.presence[lane].count() if any(w.connected for w in workers) else None)
        return counts

    def request_plan(self) -> bool:
        return self.link.request_plan(self.lane_counts())

    def status(self) -> dict:
        return {
            "state": self.controller.state,
            "readers": [{"lane": w.cfg.lane, "connected": w.connected} for w in self.readers],
            "lamp_fault": bool(self.controller.fault and "lamp" in self.controller.fault),
            "conflict": bool(self.controller.fault and "lamp" not in self.controller.fault),
            "uptime_s": round(time.monotonic() - STARTED, 1),
        }

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())  # E17: just set a flag
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())

        self.controller.start()  # signals first: they must run even with no network
        for worker in self.readers:
            worker.start()
        self.link.start()
        sd_notify("READY=1")

        next_beat = 0.0
        while not self.stop.wait(1.0):
            now = time.monotonic()
            # Feed the systemd watchdog only while the controller is alive and ticking
            if self.controller.is_alive() and now - self.controller.last_tick < 5:
                sd_notify("WATCHDOG=1")
            if now >= next_beat:
                next_beat = now + self.cfg.heartbeat_seconds
                if self.link.connected:
                    self.link.publish_status(online=True)

        logger.info("Shutting down")
        self.controller.join(timeout=10)
        for worker in self.readers:
            worker.join(timeout=5)
        self.link.stop()
        sd_notify("STOPPING=1")
        return 0


def main() -> int:
    cfg = config_mod.load()
    setup_logging(cfg.log_level)
    logger.info("FlexTraff edge %s for junction %s (%s)", cfg.firmware, cfg.junction_id, cfg.topic_prefix)
    return EdgeService(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
