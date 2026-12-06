"""Edge tests: protocol v2, reader parsing, presence counting and the per-approach signal controller."""

import json

import pytest

from flextraff_edge import protocol
from flextraff_edge.config import EdgeConfig, ReaderConfig
from flextraff_edge.controller import (
    GREEN,
    RED,
    YELLOW,
    ClockSync,
    LogDriver,
    PlanBook,
    SignalController,
    scheduled_state,
)
from flextraff_edge.link import CloudLink
from flextraff_edge.presence import ApproachPresence, tag_hash
from flextraff_edge.reader import R2000Parser, ReaderWorker, ScanParser, accept

KEY = "k" * 40
T0 = 1_800_000_000.0  # a cycle start in wall-clock seconds


def plan_msgs(greens=(30, 15, 20, 15), yellow=5, all_red=2, start=T0, issued=None, mode="adaptive"):
    """The four per-approach plans the backend sends for one cycle (mirrors build_cycle_plans)."""
    slot = yellow + all_red
    cycle = sum(greens) + 4 * slot
    count_at = sum(greens) + 3 * slot  # start of the last approach's yellow
    issued = start - 3 if issued is None else issued
    msgs = []
    for i, g in enumerate(greens):
        msgs.append(protocol.sign({
            "v": 2, "junction_id": 1, "approach": i + 1, "mode": mode, "cycle_start": start,
            "cycle_time": cycle, "green_start": sum(greens[:i]) + i * slot, "green_time": g,
            "yellow_time": yellow, "all_red_time": all_red, "count_at": count_at,
            "green_times": list(greens), "issued_at": issued, "expires_at": start + cycle,
        }, KEY))
    return msgs


def plan_for(approach, now=T0 - 2, **kw):
    return protocol.validate_plan(plan_msgs(**kw)[approach - 1], 1, approach, KEY, now)


# ── protocol ────────────────────────────────────────────────────────────────


def test_signature_matches_backend_canonical_form():
    # Same bytes the backend signs: sorted keys, no whitespace, UTF-8
    msg = {"v": 2, "b": [1, None], "a": "é"}
    assert protocol.canonical(msg) == '{"a":"é","b":[1,null],"v":2}'.encode()
    assert protocol.verify(protocol.sign(msg, KEY), KEY)


def test_valid_plan_gives_this_approach_its_slot():
    p = plan_for(2)
    assert p.green_on == T0 + 37 and p.green_time == 15 and p.red_on == T0 + 57
    assert p.count_time == T0 + 101 and p.cycle_end == T0 + 108


def mutate(field, value, approach=1):
    msg = dict(plan_msgs()[approach - 1])
    msg[field] = value
    return protocol.sign(msg, KEY)


@pytest.mark.parametrize("field,value", [
    ("junction_id", 2),
    ("approach", 3),
    ("green_time", 0),
    ("green_time", 999),
    ("yellow_time", 1),
    ("all_red_time", 0),
    ("green_start", 100),          # slot runs past the end of the cycle
    ("expires_at", T0 + 999),      # inconsistent with the cycle
    ("count_at", 500),
    ("v", 1),
])
def test_plan_validation_rejects_bad_plans(field, value):
    assert protocol.validate_plan(mutate(field, value), 1, 1, KEY, T0 - 2) is None


def test_forged_stale_or_clock_skewed_plans_rejected():
    msg = dict(plan_msgs()[0])
    msg["green_time"] = 90
    assert protocol.validate_plan(msg, 1, 1, KEY, T0 - 2) is None              # forged
    assert protocol.validate_plan(plan_msgs()[0], 1, 1, "x" * 40, T0 - 2) is None
    assert protocol.validate_plan(plan_msgs()[0], 1, 1, KEY, T0 + 200) is None  # cycle already over
    # Upcoming cycle but issued long before it arrived (queued during an outage)
    old = plan_msgs(issued=T0 - 400, start=T0)[0]
    assert protocol.validate_plan(old, 1, 1, KEY, T0 - 10) is None
    # This Pi's clock is behind the backend's: issued_at is in its future
    assert protocol.validate_plan(plan_msgs()[0], 1, 1, KEY, T0 - 5) is None
    # A retained plan for the running cycle after a reboot is fine even though it is old
    assert protocol.validate_plan(plan_msgs()[0], 1, 1, KEY, T0 + 50) is not None


# ── reader parsing ─────────────────────────────────────────────────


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
    cfg = ReaderConfig(host="x", antennas=[1], min_rssi=50)
    assert accept(cfg, 1, 60)
    assert not accept(cfg, 2, 60)
    assert not accept(cfg, 1, 40)


# ── presence ─────────────────────────────────────────────────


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


# ── plan book ───────────────────────────────────────────────────────────────


def test_plan_book_keeps_running_cycle_and_rejects_overlaps():
    book = PlanBook()
    now = T0 - 2
    assert book.offer(plan_for(1), now)
    assert not book.offer(plan_for(1), now)                                  # duplicate
    shifted = plan_for(1, now=T0 + 40 - 2, start=T0 + 40)
    assert not book.offer(shifted, T0 + 40 - 2)                              # overlaps the running cycle
    nxt = plan_for(1, now=T0 + 106, start=T0 + 108, issued=T0 + 104)
    assert book.offer(nxt, T0 + 106)                                         # next cycle chains on
    # A changed plan for a cycle that is already running is refused
    redo = plan_for(1, now=T0 + 50, greens=(60, 15, 20, 15), issued=T0 + 49)
    assert not book.offer(redo, T0 + 50)
    assert book.at(T0 + 10).cycle_start == T0 and book.at(T0 + 110).cycle_start == T0 + 108
    assert book.at(T0 - 1) is None


# ── controller ──────────────────────────────────────────────────────────────


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class RecordingDriver(LogDriver):
    def __init__(self):
        super().__init__()
        self.fault = False
        self.welded = False

    def lamp_fault(self):
        return self.fault

    def read_back(self):
        return GREEN if self.welded else super().read_back()


def make_controller(approach, clock, synced=True, plans=None):
    sent = []
    book = PlanBook()
    for p in plans or []:
        book.offer(p, clock())
    sync = ClockSync(required=False) if synced else ClockSync(required=True)
    sync._tool = None if not synced else sync._tool
    c = SignalController(RecordingDriver(), book, sync, lambda nxt: sent.append((clock(), nxt)) or True,
                         stop=None, wall=clock, monotonic=clock, sleep=lambda dt: True)
    c.pause = lambda s: None
    return c, sent


def run_junction(greens=(30, 15, 20, 15), cycles=2):
    clock = Clock(T0 - 3)
    ctrls = []
    for a in (1, 2, 3, 4):
        plans = [plan_for(a, now=clock(), greens=greens)]
        cycle = plans[0].cycle_time
        for k in range(1, cycles):
            plans.append(protocol.validate_plan(
                plan_msgs(greens=greens, start=T0 + k * cycle, issued=T0 + k * cycle - 3)[a - 1],
                1, a, KEY, T0 + k * cycle - 3))
        c, sent = make_controller(a, clock)
        for p in plans:
            c.plans.offer(p, min(clock(), p.cycle_start - 3))
        ctrls.append((c, sent))
    timeline = []
    while clock.t < T0 + cycles * plans[0].cycle_time + 1:
        for c, _ in ctrls:
            c.tick()
        timeline.append((round(clock.t - T0, 1), [c.signal for c, _ in ctrls]))
        clock.t += 0.1
    return ctrls, timeline


def test_four_pis_never_show_two_non_red_approaches_and_follow_their_slots():
    ctrls, timeline = run_junction()
    for _, signals in timeline:
        assert sum(s != RED for s in signals) <= 1
    at = dict(timeline)
    assert at[1.0] == [GREEN, RED, RED, RED]
    assert at[31.0] == [YELLOW, RED, RED, RED]
    assert at[36.0] == [RED] * 4                    # all-red clearance
    assert at[38.0] == [RED, GREEN, RED, RED]
    assert at[110.0] == [GREEN, RED, RED, RED]      # second cycle


def test_every_pi_sends_one_count_per_cycle_during_the_last_yellow():
    ctrls, _ = run_junction(cycles=2)
    for _c, sent in ctrls:
        # then, with no further plan, a schedule request (None)
        assert [nxt for _, nxt in sent][:3] == [T0 + 108, T0 + 216, None]
        assert sent[0][0] == pytest.approx(T0 + 101, abs=0.11)   # last approach's yellow starts at +101


def test_no_plan_or_unsynced_clock_means_red_and_a_schedule_request():
    clock = Clock(T0)
    c, sent = make_controller(1, clock)
    for _ in range(60):
        c.tick()
        clock.t += 0.1
    assert c.signal == RED and c.state == "NO_PLAN"
    assert [nxt for _, nxt in sent] == [None, None]            # bootstrap every 5 s

    clock = Clock(T0 + 1)
    c, _ = make_controller(1, clock, synced=False, plans=[plan_for(1)])
    c.tick()
    assert c.signal == RED and c.state == "CLOCK_UNSYNCED"


def test_green_is_never_cut_straight_to_red():
    clock = Clock(T0 + 1)
    c, _ = make_controller(1, clock, plans=[plan_for(1)])
    c.tick()
    assert c.signal == RED                     # just booted: all-red clearance first
    for _ in range(25):
        clock.t += 0.1
        c.tick()
    assert c.signal == GREEN
    c.plans = PlanBook()                       # schedule disappears mid-green
    c.tick()
    assert c.signal == YELLOW
    for _ in range(25):
        clock.t += 0.1
        c.tick()
    assert c.signal == YELLOW                  # held for at least MIN_YELLOW
    clock.t += 1
    c.tick()
    assert c.signal == RED


def test_scheduled_state():
    p = plan_for(1)
    assert scheduled_state(p, T0 + 29.9) == GREEN
    assert scheduled_state(p, T0 + 30) == YELLOW
    assert scheduled_state(p, T0 + 35) == RED
    assert scheduled_state(None, T0) == RED


def test_lamp_fault_or_readback_mismatch_latches_red():
    clock = Clock(T0 + 1)
    c, _ = make_controller(1, clock, plans=[plan_for(1)])
    c.driver.fault = True
    c.run()
    assert c.state == "FAULT" and "lamp" in c.fault and c.signal == RED

    clock = Clock(T0 + 1)
    c, _ = make_controller(1, clock, plans=[plan_for(1)])
    c.driver.welded = True
    c.run()
    assert c.state == "FAULT" and "read-back" in c.fault


# ── reader health and link ──────────────────────────────────────────────────


def test_reader_idle_timeout_marks_reader_down():
    clock = Clock(100.0)
    w = ReaderWorker(ReaderConfig(host="x", idle_timeout=10), lambda epc: None, stop=None, clock=clock)
    assert not w.healthy
    w.connected, w.last_data = True, 95.0
    assert w.healthy
    clock.t = 106.0
    assert not w.healthy
    assert ReaderWorker(ReaderConfig(host="x", poll_command_hex="A0040189 01D1"), print, None)._poll == bytes.fromhex(
        "A004018901D1")


def edge_cfg(**kw):
    base = dict(junction_id=1, approach=2, signing_key=KEY, reader=ReaderConfig(host="x"), device_id="pi-j1-a2",
                env="development", tls=False)
    base.update(kw)
    return EdgeConfig(**base)


def test_link_publishes_signed_count_for_its_own_approach_only():
    cfg = edge_cfg()
    book = PlanBook()
    link = CloudLink(cfg, book, count=lambda: 7, status=dict)
    published = []
    link.client.publish = lambda topic, payload, qos=0, retain=False: published.append((topic, payload)) or \
        type("I", (), {"rc": 0})()
    link.client.is_connected = lambda: True
    assert link.send_count(T0 + 108)
    topic, payload = published[0]
    assert topic == "flextraff/development/junction/1/approach/2/count"
    msg = json.loads(payload)
    assert protocol.verify(msg, KEY) and msg["count"] == 7 and msg["approach"] == 2
    assert msg["next_cycle_start"] == T0 + 108

    # Only its own approach's plan is accepted
    assert not link.accept_plan(plan_msgs()[0], T0 - 2)
    assert link.accept_plan(plan_msgs()[1], T0 - 2)


def test_config_rejects_bad_approach_and_unsynced_production():
    with pytest.raises(ValueError):
        edge_cfg(approach=5).validate()
    with pytest.raises(ValueError):
        edge_cfg(env="production", tls=True, require_clock_sync=False).validate()
    edge_cfg().validate()
