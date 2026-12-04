"""
Signal phase controller (E2, E9, M3, M4, M13, M14, M15).

The controller owns the junction's signal sequence:

    for each approach N, S, E, W:  GREEN -> YELLOW -> ALL-RED

Exactly one approach may be non-red at any moment. Every output change goes
through ``ConflictMonitor``; if two approaches are ever commanded or read back
as non-red, or the lamp monitor reports a fault, the controller drops into
FLASH (all approaches flashing yellow) and stays there until a technician
restarts it. A software monitor does not replace a hardware conflict monitor
(a relay interlock that physically prevents conflicting greens); install both.

Green times come from the newest valid cloud plan at the moment each green
starts. With no valid plan the controller runs its local fixed-time plan, so
the junction keeps working without the network.
"""

import json
import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

RED, YELLOW, GREEN, FLASH_YELLOW = "RED", "YELLOW", "GREEN", "FLASH_YELLOW"
LANE_NAMES = ["North", "South", "East", "West"]


# ── Output drivers ──────────────────────────────────────────────────────────


class OutputDriver:
    """Sets lamp states. `read_back` returns what the hardware actually shows."""

    def set_states(self, states: List[str]) -> None:
        raise NotImplementedError

    def read_back(self) -> List[str]:
        raise NotImplementedError

    def lamp_fault(self) -> bool:
        return False

    def flash(self, on: bool) -> None:
        self.set_states([FLASH_YELLOW if on else RED] * 4)


class LogDriver(OutputDriver):
    """Bench/test driver: remembers and logs the commanded states."""

    def __init__(self) -> None:
        self.states = [RED] * 4

    def set_states(self, states: List[str]) -> None:
        if states != self.states:
            logger.info("Signals: %s", " ".join(f"{n[0]}={s}" for n, s in zip(LANE_NAMES, states, strict=False)))
        self.states = list(states)

    def read_back(self) -> List[str]:
        return list(self.states)


class GpioDriver(OutputDriver):
    """Drives one red/yellow/green relay per approach through gpiozero.

    Read-back uses the output pin state; wire lamp-current sensing to
    `lamp_fault_pin` so a blown lamp or welded relay is detected (M14).
    """

    def __init__(self, pins: Dict[str, "object"], lamp_fault_pin: Optional[int] = None) -> None:
        from gpiozero import DigitalInputDevice, DigitalOutputDevice  # only on the Pi

        self.out = []
        for lane in ("1", "2", "3", "4"):
            p = pins[lane]
            self.out.append({
                RED: DigitalOutputDevice(p.red, initial_value=True),
                YELLOW: DigitalOutputDevice(p.yellow, initial_value=False),
                GREEN: DigitalOutputDevice(p.green, initial_value=False),
            })
        self.fault_input = DigitalInputDevice(lamp_fault_pin) if lamp_fault_pin is not None else None

    def set_states(self, states: List[str]) -> None:
        # Turn things off before turning things on so no instant shows two greens
        for lane, state in zip(self.out, states, strict=False):
            for colour, dev in lane.items():
                if colour != state and not (state == FLASH_YELLOW and colour == YELLOW):
                    dev.off()
        for lane, state in zip(self.out, states, strict=False):
            lane[YELLOW if state == FLASH_YELLOW else state].on()

    def read_back(self) -> List[str]:
        states = []
        for lane in self.out:
            lit = [c for c, dev in lane.items() if dev.value]
            states.append(lit[0] if len(lit) == 1 else ("DARK" if not lit else "MULTI"))
        return states

    def lamp_fault(self) -> bool:
        return bool(self.fault_input and self.fault_input.value)


# ── Conflict monitor ────────────────────────────────────────────────────────


class ConflictError(RuntimeError):
    pass


class ConflictMonitor:
    @staticmethod
    def check(states: List[str]) -> None:
        if any(s not in (RED, YELLOW, GREEN) for s in states):
            raise ConflictError(f"invalid lamp state {states}")
        if sum(1 for s in states if s != RED) > 1:
            raise ConflictError(f"more than one approach not red: {states}")


# ── Plans ───────────────────────────────────────────────────────────────────


class PlanStore:
    """Holds the newest accepted plan and the local fallback plan (persisted to disk)."""

    def __init__(self, fallback_green: List[int], fallback_yellow: int, all_red: int, state_dir: str,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.all_red = all_red
        self._lock = threading.Lock()
        self._plan: Optional[dict] = None
        self._received_at = 0.0
        self._last_issued = 0.0
        self._fresh = threading.Event()
        self._path = os.path.join(state_dir, "fallback_plan.json")
        self.fallback = {"green_times": list(fallback_green), "yellow_time": fallback_yellow}
        self._load_fallback()

    def _load_fallback(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if len(saved["green_times"]) == 4 and all(5 <= g <= 180 for g in saved["green_times"]):
                self.fallback = {"green_times": saved["green_times"], "yellow_time": int(saved["yellow_time"])}
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def offer(self, plan: dict) -> bool:
        """Accept a validated plan unless it is older than the one we already have."""
        with self._lock:
            if plan["issued_at"] < self._last_issued:
                return False
            self._plan = plan
            self._last_issued = plan["issued_at"]
            self._received_at = self.clock()  # monotonic: immune to NTP jumps (E14)
            if plan.get("fallback") and plan["fallback"] != self.fallback:
                self.fallback = plan["fallback"]
                self._save_fallback()
        self._fresh.set()
        return True

    def _save_fallback(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.fallback, fh)
            os.replace(tmp, self._path)
        except OSError:
            logger.warning("Could not persist fallback plan to %s", self._path)

    def current(self) -> Optional[dict]:
        with self._lock:
            if self._plan and self.clock() - self._received_at < self._plan["ttl"]:
                return self._plan
            return None

    def expect_fresh(self) -> None:
        self._fresh.clear()

    def wait_fresh(self, timeout: float) -> bool:
        return self._fresh.wait(timeout)


# ── Controller ──────────────────────────────────────────────────────────────


class PhaseController(threading.Thread):
    def __init__(
        self,
        driver: OutputDriver,
        plans: PlanStore,
        on_phase_change: Callable[[], bool],
        stop: threading.Event,
        plan_wait: float = 1.5,
        sleep: Optional[Callable[[float], bool]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(name="phase-controller", daemon=True)
        self.driver = driver
        self.plans = plans
        self.on_phase_change = on_phase_change  # sends a plan request; returns False if offline
        self.stop_event = stop
        self.plan_wait = plan_wait
        self._sleep = sleep or stop.wait     # returns True when stopping
        self.clock = clock
        self.state = "STARTING"
        self.fault: Optional[str] = None
        self.cycles = 0
        self.last_tick = self.clock()

    # Every output goes through here
    def _apply(self, states: List[str]) -> None:
        ConflictMonitor.check(states)
        if self.driver.lamp_fault():
            raise ConflictError("lamp fault reported by the lamp monitor")
        self.driver.set_states(states)
        actual = self.driver.read_back()
        if actual != states:
            raise ConflictError(f"read-back {actual} differs from commanded {states}")
        self.last_tick = self.clock()

    def _hold(self, seconds: float) -> bool:
        """Wait `seconds`, re-checking the lamp monitor every 0.5 s. True = stop requested."""
        end = self.clock() + seconds
        while True:
            remaining = end - self.clock()
            if remaining <= 0:
                return False
            if self._sleep(min(0.5, remaining)):
                return True
            if self.driver.lamp_fault():
                raise ConflictError("lamp fault reported by the lamp monitor")
            self.last_tick = self.clock()

    def run(self) -> None:
        try:
            self._apply([RED] * 4)
            self._run_cycles()
        except ConflictError as exc:
            self._enter_flash(str(exc))
        except Exception as exc:  # any bug must fail safe, not leave lamps in an unknown state
            logger.exception("Controller crashed")
            self._enter_flash(f"controller error: {exc}")

    def _run_cycles(self) -> None:
        while not self.stop_event.is_set():
            for lane in range(4):
                plan = self.plans.current()
                if plan:
                    greens, yellow, all_red = plan["green_times"], plan["yellow_time"], plan["all_red_time"]
                    self.state = "RUNNING"
                else:
                    fb = self.plans.fallback
                    greens, yellow, all_red = fb["green_times"], fb["yellow_time"], self.plans.all_red
                    self.state = "FALLBACK"

                states = [RED] * 4
                states[lane] = GREEN
                self._apply(states)
                if self._hold(greens[lane]):
                    break
                states[lane] = YELLOW
                self._apply(states)
                if self._hold(yellow):
                    break
                self._apply([RED] * 4)

                # Ask for the next plan during all-red; use it if it arrives in time (M15, E8)
                self.plans.expect_fresh()
                online = self.on_phase_change()
                started = self.clock()
                if self._hold(all_red):
                    break
                remaining = self.plan_wait - (self.clock() - started)
                if online and remaining > 0:
                    self.plans.wait_fresh(remaining)
            else:
                self.cycles += 1
                continue
            break
        self._safe_stop()

    def _safe_stop(self) -> None:
        self.state = "STOPPED"
        try:
            self.driver.set_states([RED] * 4)
        except Exception:
            logger.exception("Could not set all-red on shutdown")

    def _enter_flash(self, reason: str) -> None:
        self.fault = reason
        self.state = "FLASH"
        logger.critical("SIGNAL FAULT, entering flash mode: %s", reason)
        on = True
        while not self.stop_event.is_set():
            try:
                self.driver.flash(on)
            except Exception:
                logger.exception("Flash output failed")
            on = not on
            self.last_tick = self.clock()
            if self._sleep(0.5):
                break
