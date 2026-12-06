"""
Signal controller for one approach.

Every Pi of a junction runs the same cycle, which the backend schedules in
wall-clock time: each Pi gets only its own slot (green from/to, yellow, then
red until the next cycle). Because the slots of the four approaches never
overlap and are separated by an all-red clearance, two approaches are never
green together as long as the Pis' clocks agree. So:

* green is shown only inside a slot from a valid, signed plan, and only while
  the system clock is NTP-synchronised;
* without a plan for the current moment the approach shows RED, which can never
  conflict with another approach;
* a green always ends through yellow (at least MIN_YELLOW seconds), and red
  lasts at least the all-red time before the next green;
* a lamp fault or a read-back mismatch latches the approach to RED until a
  technician restarts the service.

A software check on one Pi cannot see the other approaches' lamps. Install a
hardware conflict monitor / relay interlock across the junction as well.
"""

import logging
import shutil
import subprocess
import threading
import time
from typing import Callable, List, Optional

from .protocol import MIN_YELLOW, Plan

logger = logging.getLogger(__name__)

RED, YELLOW, GREEN = "RED", "YELLOW", "GREEN"
TICK = 0.1


# ── Output drivers ──────────────────────────────────────────────────────────


class OutputDriver:
    """Sets this approach's lamp. `read_back` returns what the hardware reports."""

    def set_state(self, state: str) -> None:
        raise NotImplementedError

    def read_back(self) -> str:
        raise NotImplementedError

    def lamp_fault(self) -> bool:
        return False


class LogDriver(OutputDriver):
    """Bench/test driver: remembers and logs the commanded state."""

    def __init__(self, name: str = "approach") -> None:
        self.name = name
        self.state = RED

    def set_state(self, state: str) -> None:
        if state != self.state:
            logger.info("Signal %s: %s", self.name, state)
        self.state = state

    def read_back(self) -> str:
        return self.state


class GpioDriver(OutputDriver):
    """Drives the red/yellow/green relays of one approach through gpiozero.

    Read-back uses the output pin state; wire lamp-current sensing to
    `lamp_fault_pin` so a blown lamp or welded relay is detected.
    """

    def __init__(self, pins, lamp_fault_pin: Optional[int] = None) -> None:
        from gpiozero import DigitalInputDevice, DigitalOutputDevice  # only on the Pi

        self.out = {
            RED: DigitalOutputDevice(pins.red, initial_value=True),
            YELLOW: DigitalOutputDevice(pins.yellow, initial_value=False),
            GREEN: DigitalOutputDevice(pins.green, initial_value=False),
        }
        self.fault_input = DigitalInputDevice(lamp_fault_pin) if lamp_fault_pin is not None else None

    def set_state(self, state: str) -> None:
        # Turn the new lamp on before the old one goes off, so the approach is never dark.
        self.out[state].on()
        for colour, dev in self.out.items():
            if colour != state:
                dev.off()

    def read_back(self) -> str:
        lit = [c for c, dev in self.out.items() if dev.value]
        return lit[0] if len(lit) == 1 else ("DARK" if not lit else "MULTI")

    def lamp_fault(self) -> bool:
        return bool(self.fault_input and self.fault_input.value)


class SignalFault(RuntimeError):
    pass


# ── Clock ───────────────────────────────────────────────────────────────────


class ClockSync:
    """Is the system clock NTP-synchronised? Asks systemd (timesyncd or chrony) every 30 s."""

    def __init__(self, required: bool = True, interval: float = 30.0) -> None:
        self.required = required
        self.interval = interval
        self._checked = -1e9
        self._ok = not required
        self._tool = shutil.which("timedatectl")

    def ok(self) -> bool:
        if not self.required:
            return True
        now = time.monotonic()
        if now - self._checked >= self.interval:
            self._checked = now
            self._ok = self._query()
        return self._ok

    def _query(self) -> bool:
        if not self._tool:
            return False
        try:
            out = subprocess.run(  # noqa: S603 (fixed argv, no shell)
                [self._tool, "show", "-p", "NTPSynchronized", "--value"],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return out.stdout.strip() == "yes"


# ── Plans ───────────────────────────────────────────────────────────────────


class PlanBook:
    """Accepted plans for this approach (the running cycle and the next one)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._plans: List[Plan] = []

    def offer(self, plan: Plan, now: float) -> bool:
        with self._lock:
            self._plans = [p for p in self._plans if p.cycle_end > now]
            for i, p in enumerate(self._plans):
                if p.cycle_start == plan.cycle_start:
                    # Same cycle re-sent (e.g. after a backend restart). It may only
                    # change before the cycle starts, never under a running cycle.
                    if plan == p:
                        return False
                    if now < p.cycle_start and plan.issued_at > p.issued_at:
                        self._plans[i] = plan
                        return True
                    return False
                if plan.cycle_start < p.cycle_end and p.cycle_start < plan.cycle_end:
                    logger.warning("Rejected plan for cycle %.1f: overlaps accepted cycle %.1f",
                                   plan.cycle_start, p.cycle_start)
                    return False
            self._plans.append(plan)
            self._plans.sort(key=lambda p: p.cycle_start)
            return True

    def at(self, t: float) -> Optional[Plan]:
        with self._lock:
            for p in self._plans:
                if p.cycle_start <= t < p.cycle_end:
                    return p
        return None

    def upcoming(self, t: float) -> List[Plan]:
        with self._lock:
            return [p for p in self._plans if p.cycle_end > t]


def scheduled_state(plan: Optional[Plan], t: float) -> str:
    if plan is None:
        return RED
    if plan.green_on <= t < plan.yellow_on:
        return GREEN
    if plan.yellow_on <= t < plan.red_on:
        return YELLOW
    return RED


# ── Controller ──────────────────────────────────────────────────────────────


class SignalController(threading.Thread):
    def __init__(
        self,
        driver: OutputDriver,
        plans: PlanBook,
        clock_sync: ClockSync,
        send_count: Callable[[Optional[float]], bool],
        stop: threading.Event,
        bootstrap_interval: float = 5.0,
        wall: Callable[[], float] = time.time,
        sleep: Optional[Callable[[float], bool]] = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(name="signal-controller", daemon=True)
        self.driver = driver
        self.plans = plans
        self.clock_sync = clock_sync
        self.send_count = send_count          # (next_cycle_start or None) -> published?
        self.stop_event = stop
        self.bootstrap_interval = bootstrap_interval
        self.wall = wall
        self._sleep = sleep or stop.wait      # returns True when stopping
        self.monotonic = monotonic
        self.pause: Callable[[float], None] = time.sleep  # blocking wait used only on shutdown
        self.state = "STARTING"
        self.signal = RED
        self.fault: Optional[str] = None
        self.cycle_start: Optional[float] = None
        self.last_tick = monotonic()
        self._since = monotonic()             # when the current signal started
        self._min_red = 0.0
        self._counted: set = set()
        self._last_bootstrap = -1e9

    # Every output goes through here
    def _show(self, state: str) -> None:
        if self.driver.lamp_fault():
            raise SignalFault("lamp fault reported by the lamp monitor")
        if state != self.signal:
            self.driver.set_state(state)
            self.signal = state
            self._since = self.monotonic()
        actual = self.driver.read_back()
        if actual != state:
            raise SignalFault(f"read-back {actual} differs from commanded {state}")

    def _next_signal(self, wanted: str) -> str:
        """Apply the transition rules: GREEN -> YELLOW (>= MIN_YELLOW) -> RED (>= all-red) -> GREEN."""
        held = self.monotonic() - self._since
        if self.signal == GREEN:
            return GREEN if wanted == GREEN else YELLOW
        if self.signal == YELLOW:
            if wanted == YELLOW or held < MIN_YELLOW:
                return YELLOW
            return RED
        # RED: never jump to yellow; green only after the clearance time
        if wanted == GREEN and held >= self._min_red:
            return GREEN
        return RED

    def tick(self) -> None:
        now = self.wall()
        plan = self.plans.at(now)
        synced = self.clock_sync.ok()
        if self.fault:
            wanted = RED
        elif not synced:
            wanted, self.state = RED, "CLOCK_UNSYNCED"
        elif plan is None:
            wanted, self.state = RED, "NO_PLAN"
        else:
            wanted, self.state = scheduled_state(plan, now), "RUNNING"
        if plan is not None:
            self._min_red = plan.all_red_time
            self.cycle_start = plan.cycle_start
        self._show(RED if self.fault else self._next_signal(wanted))
        self._report_counts(now)
        self.last_tick = self.monotonic()

    def _report_counts(self, now: float) -> None:
        """Send this approach's count once per cycle at the agreed moment; ask for a schedule if we have none."""
        upcoming = self.plans.upcoming(now)
        for p in upcoming:
            if p.cycle_start not in self._counted and p.count_time <= now < p.cycle_end:
                self._counted.add(p.cycle_start)
                self.send_count(p.cycle_end)
        self._counted = {c for c in self._counted if any(p.cycle_start == c for p in upcoming)}
        if not upcoming and now - self._last_bootstrap >= self.bootstrap_interval:
            self._last_bootstrap = now
            self.send_count(None)

    def run(self) -> None:
        try:
            try:
                self._show(RED)
            except SignalFault as exc:
                self._latch_fault(str(exc))
            self._since = self.monotonic()
            while True:
                try:
                    self.tick()
                except SignalFault as exc:
                    self._latch_fault(str(exc))
                if self._sleep(TICK):
                    break
        except Exception as exc:  # any bug must fail safe, not leave the lamp in an unknown state
            logger.exception("Controller crashed")
            self._latch_fault(f"controller error: {exc}")
            while not self._sleep(TICK):
                self.last_tick = self.monotonic()
        self._safe_stop()

    def _latch_fault(self, reason: str) -> None:
        if not self.fault:
            logger.critical("SIGNAL FAULT on this approach, holding RED until restart: %s", reason)
        self.fault = reason
        self.state = "FAULT"
        try:
            self.driver.set_state(RED)
            self.signal = RED
        except Exception:
            logger.exception("Could not set RED after fault")
        self.last_tick = self.monotonic()

    def _safe_stop(self) -> None:
        """On shutdown end a green through yellow, then hold red."""
        try:
            if self.signal == GREEN:
                self.driver.set_state(YELLOW)
                self.pause(MIN_YELLOW)
            self.driver.set_state(RED)
            self.signal = RED
        except Exception:
            logger.exception("Could not set RED on shutdown")
        if not self.fault:
            self.state = "STOPPED"
