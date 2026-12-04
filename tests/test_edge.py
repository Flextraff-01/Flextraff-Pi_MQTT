"""Edge controller tests: protocol, reader parsing, presence counting and the phase state machine."""

import threading
import time

import pytest

from flextraff_edge import protocol
from flextraff_edge.config import ReaderConfig
from flextraff_edge.controller import (
    GREEN,
    RED,
    YELLOW,
    ConflictError,
    ConflictMonitor,
    LogDriver,
    PhaseController,
    PlanStore,
)
from flextraff_edge.presence import ApproachPresence, tag_hash
from flextraff_edge.reader import R2000Parser, ScanParser, accept

KEY = "k" * 40


# ── protocol ────────────────────────────────────────────────────────────────


def test_signature_matches_backend_canonical_form():
    # Same bytes the backend signs: sorted keys, no whitespace, UTF-8
    msg = {"v": 1, "b": [1, None], "a": "é"}
    assert protocol.canonical(msg) == '{"a":"é","b":[1,null],"v":1}'.encode()
    assert protocol.verify(protocol.sign(msg, KEY), KEY)


def plan_msg(**overrides):
    msg = {"v": 1, "junction_id": 1, "request_id": "r1", "plan_id": None, "mode": "adaptive",
           "green_times": [30, 15, 20, 15], "yellow_time": 5, "all_red_time": 2, "cycle_time": 108,
           "issued_at": 1000, "expires_at": 1300,
           "fallback": {"green_times": [25, 25, 25, 25], "yellow_time": 5}}
    msg.update(overrides)
    return protocol.sign(msg, KEY)


@pytest.mark.parametrize("bad", [
    {"junction_id": 2},
    {"green_times": [30, 15, 20]},
    {"green_times": [0, 15, 20, 15]},
    {"green_times": [999, 15, 20, 15]},
    {"yellow_time": 0},
    {"expires_at": 900},
    {"v": 2},
])
def test_plan_validation_rejects_bad_plans(bad):
    assert protocol.validate_plan(plan_msg(**bad), 1, KEY) is None


def test_forged_plan_rejected():
    msg = plan_msg()
    msg["green_times"] = [180, 5, 5, 5]
    assert protocol.validate_plan(msg, 1, KEY) is None
    assert protocol.validate_plan(plan_msg(), 1, "other-key" * 5) is None
    assert protocol.validate_plan(plan_msg(), 1, KEY)["ttl"] == 300


# ── reader parsing (E3, E6) ─────────────────────────────────────────────────


def r2000_frame(epc: bytes, antenna: int = 1, rssi: int = 60) -> bytes:
    data = bytes([(antenna - 1) & 0x03]) + b"\x30\x00" + epc + bytes([rssi])
    body = bytes([0xA0, len(data) + 3, 0x01, 0x89]) + data
    return body + bytes([(-sum(body)) & 0xFF])


def test_r2000_parser_handles_split_frames_and_bad_checksums():
    epc = bytes.fromhex("34161FA8203286D4E0000001")
    frame = r2000_frame(epc, antenna=2, rssi=70)
    p = R2000Parser()
    assert p.feed(b"\x00\xff" + frame[:5]) == []          # garbage + partial frame
    assert p.feed(frame[5:]) == [(epc.hex().upper(), 2, 70)]
    corrupted = bytearray(frame)
    corrupted[8] ^= 0xFF
    assert p.feed(bytes(corrupted) + frame) == [(epc.hex().upper(), 2, 70)]
    assert p.bad_frames == 1


def test_scan_parser_is_byte_aligned_and_keeps_partial_epcs():
    p = ScanParser(12, ["34"])
    epc = bytes.fromhex("34161FA8203286D4E0000001")
    # "30" inside another byte (0x03 0x0A) must not start a tag the way the old hex search did
    assert p.feed(b"\x03\x0a" + epc[:6]) == []
    assert p.feed(epc[6:]) == [(epc.hex().upper(), None, None)]
    assert p.feed(b"\x34" + b"\x00" * 11) == []  # padding is not a tag


def test_zone_gating_by_antenna_and_rssi():
    cfg = ReaderConfig(lane=1, host="x", antennas=[1], min_rssi=50)
    assert accept(cfg, 1, 60)
    assert not accept(cfg, 2, 60)
    assert not accept(cfg, 1, 40)


# ── presence (E5, E10, E19) ─────────────────────────────────────────────────


def test_presence_counts_standing_queue_every_phase_and_forgets_departed_cars():
    now = [0.0]
    p = ApproachPresence(timeout=8, clock=lambda: now[0])
    p.saw("a"), p.saw("b")
    assert p.count() == 2
    for _ in range(10):                # "a" waits through several phases, still read
        now[0] += 5
        p.saw("a")
    assert p.count() == 1              # "b" drove off and is no longer counted
    now[0] += 9
    assert p.count() == 0
    assert p._seen == {}               # memory released


def test_tag_hash_hides_epc():
    h = tag_hash("34161FA8203286D4E0000001", KEY)
    assert len(h) == 16 and "34161FA8" not in h


# ── controller (E2, M3, M13, M14) ───────────────────────────────────────────


class RecordingDriver(LogDriver):
    def __init__(self):
        super().__init__()
        self.history = []
        self.fault = False

    def set_states(self, states):
        super().set_states(states)
        self.history.append(list(states))

    def lamp_fault(self):
        return self.fault


def run_controller(driver, plans, cycles=1, on_phase=lambda: False):
    stop = threading.Event()
    now = [0.0]

    def fake_sleep(dt):
        now[0] += dt
        if now[0] > 10_000:  # safety net: no test scenario runs this long
            stop.set()
        return stop.is_set()

    calls = []

    def phase_change():
        calls.append(now[0])
        if len(calls) >= 4 * cycles:
            stop.set()
        return on_phase()

    c = PhaseController(driver, plans, phase_change, stop, plan_wait=0, sleep=fake_sleep, clock=lambda: now[0])
    c.run()
    return c, calls


def test_sequence_never_shows_two_non_red_approaches(tmp_path):
    driver = RecordingDriver()
    plans = PlanStore([20, 20, 20, 20], 5, 2, str(tmp_path))
    c, _ = run_controller(driver, plans, cycles=2)
    for states in driver.history:
        assert sum(s != RED for s in states) <= 1
    # N green, N yellow, all red, S green ...
    assert driver.history[1:4] == [[GREEN, RED, RED, RED], [YELLOW, RED, RED, RED], [RED] * 4]
    assert c.state == "STOPPED" and driver.states == [RED] * 4


def test_runs_fallback_without_a_plan_and_cloud_plan_when_fresh(tmp_path):
    driver = RecordingDriver()
    plans = PlanStore([20, 20, 20, 20], 5, 2, str(tmp_path))
    c, calls = run_controller(driver, plans)
    assert c.cycles == 0 and len(calls) == 4  # one request per phase change (M15)
    # fallback timing: 20 green + 5 yellow + 2 all-red per approach
    assert calls[0] == 25  # request goes out as all-red starts: 20 green + 5 yellow

    plan = protocol.validate_plan(plan_msg(green_times=[40, 15, 15, 15]), 1, KEY)
    plans2 = PlanStore([20, 20, 20, 20], 5, 2, str(tmp_path))
    plans2.offer(plan)
    _, calls2 = run_controller(RecordingDriver(), plans2)
    assert calls2[0] == 45  # 40 s green from the cloud plan + 5 yellow


def test_plan_expires_on_monotonic_clock_and_old_plans_are_ignored(tmp_path):
    now = [0.0]
    plans = PlanStore([20] * 4, 5, 2, str(tmp_path), clock=lambda: now[0])
    newer = protocol.validate_plan(plan_msg(issued_at=2000, expires_at=2300), 1, KEY)
    older = protocol.validate_plan(plan_msg(issued_at=1000, expires_at=1300), 1, KEY)
    assert plans.offer(newer)
    assert not plans.offer(older)
    now[0] += 299
    assert plans.current() is not None
    now[0] += 2
    assert plans.current() is None
    # the fallback from the plan was persisted for the next boot without network (E9)
    assert PlanStore([30] * 4, 5, 2, str(tmp_path)).fallback["green_times"] == [25, 25, 25, 25]


def test_conflict_monitor():
    ConflictMonitor.check([GREEN, RED, RED, RED])
    with pytest.raises(ConflictError):
        ConflictMonitor.check([GREEN, GREEN, RED, RED])
    with pytest.raises(ConflictError):
        ConflictMonitor.check([GREEN, YELLOW, RED, RED])


def test_lamp_fault_or_readback_mismatch_enters_flash(tmp_path):
    driver = RecordingDriver()
    driver.fault = True
    plans = PlanStore([20] * 4, 5, 2, str(tmp_path))
    stop = threading.Event()
    c = PhaseController(driver, plans, lambda: False, stop, plan_wait=0)
    t = threading.Thread(target=c.run)
    t.start()
    time.sleep(0.2)
    stop.set()
    t.join(2)
    assert c.state == "FLASH" and "lamp" in c.fault

    class BrokenRelay(RecordingDriver):
        def read_back(self):
            states = super().read_back()
            return [GREEN if i == 2 else s for i, s in enumerate(states)]  # welded relay

    c2, _ = run_controller(BrokenRelay(), PlanStore([20] * 4, 5, 2, str(tmp_path)))
    assert c2.state == "FLASH" and "read-back" in c2.fault
