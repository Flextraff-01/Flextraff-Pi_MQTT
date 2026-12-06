# FlexTraff edge ↔ cloud protocol, version 2

This is the single contract between the Raspberry Pis at a junction and the
backend. The same file is in both repositories; change both together and bump
`v` for incompatible changes.

Implementations:
* backend: `app/services/mqtt_protocol.py`, `app/services/mqtt_handler.py`
* edge: `flextraff_edge/protocol.py`, `flextraff_edge/link.py`, `flextraff_edge/controller.py`

## Topology

**One Raspberry Pi per approach.** Approaches are numbered 1–4 (North, South,
East, West) and always run in that order. Each Pi has one RFID reader and the
lamps of its own approach. It sends only its own queue count and receives only
its own slot in the junction's cycle.

The backend is the junction's scheduler: it combines the four counts, computes
the next cycle once and gives each Pi its slot in **wall-clock time** (epoch
seconds). Every Pi of a junction therefore runs the same schedule, and the
slots never overlap.

Safety rules on every Pi:

* Green only inside a slot from a valid, signed, unexpired plan, and only while
  the system clock is NTP-synchronised (`timedatectl` reports
  `NTPSynchronized=yes`). The all-red clearance (2 s) must exceed the worst
  clock difference between two Pis; NTP on a working network keeps it in
  milliseconds.
* No plan for the current moment ⇒ the approach shows **red**. Red never
  conflicts with another approach.
* Green always ends through yellow (≥ 3 s); red lasts at least the all-red time
  before a green, including after a reboot.
* A lamp fault or read-back mismatch latches the approach to red until a
  technician restarts the service.
* A plan for a cycle that has already started is never changed.

Software on four separate Pis cannot see each other's lamps. A hardware
conflict monitor / relay interlock across the junction is still required.

## Topics

`{prefix}` is `flextraff/<environment>` (`flextraff/production`,
`flextraff/staging`, `flextraff/development`). Environments never share topics.
`{j}` is the junction id, `{a}` the approach (1–4).

| Topic | Direction | QoS | Retained | Purpose |
|---|---|---|---|---|
| `{prefix}/junction/{j}/approach/{a}/count` | Pi → cloud | 1 | no | this approach's queue for the next cycle |
| `{prefix}/junction/{j}/approach/{a}/plan` | cloud → Pi | 1 | **yes** | this approach's slot in a cycle; retained so a rebooted Pi rejoins at once |
| `{prefix}/junction/{j}/approach/{a}/status` | Pi → cloud | 1 | **yes** | heartbeat every 30 s and on every state change; also the Pi's Last Will (`online: false`) |
| `{prefix}/backend/status` | cloud | 1 | yes | backend online flag |

Broker requirements (production): TLS (port 8883), a username/password per
Pi, and an ACL that lets Pi `pi-j{j}-a{a}` publish only to
`{prefix}/junction/{j}/approach/{a}/count|status` and subscribe only to
`{prefix}/junction/{j}/approach/{a}/plan`. The backend user may subscribe to
`{prefix}/junction/+/approach/+/count|status|plan` and publish to
`{prefix}/junction/+/approach/+/plan`.

The backend combines a junction's counts in memory, so **exactly one backend
instance** may have MQTT enabled. After a restart it reads its own retained
plans to learn which cycles are already scheduled.

## Signing

Every message has a `sig` field: lowercase hex HMAC-SHA256 over the canonical
JSON of the message **without** `sig` — keys sorted, separators `,` and `:`
(no spaces), UTF-8, non-ASCII kept as is (`json.dumps(body, sort_keys=True,
separators=(",", ":"), ensure_ascii=False)`).

Keys: `signing_key` in each Pi's config. On the backend, `MQTT_DEVICE_KEYS`
maps `"<junction>:<approach>"` (per Pi) or `"<junction>"` (per junction) to a
key; `MQTT_SIGNING_KEY` is the shared default. Unsigned or wrongly signed
messages are dropped.

## Messages

### Count (Pi → cloud)

```json
{"v": 2, "junction_id": 1, "approach": 2, "device_id": "pi-j1-a2", "request_id": "6f1c...",
 "seq": 812, "ts": 1764500000.25, "count": 12, "next_cycle_start": 1764500007.0, "sig": "..."}
```

* Sent by every Pi when the **last approach's yellow starts** (`cycle_start +
  count_at` from its plan). That leaves yellow + all-red seconds (7 s by
  default) to collect the four counts and deliver the next plans.
* `count`: distinct tagged vehicles currently queued on this approach. A
  vehicle is present from its first read until it has not been read for
  `presence_timeout` seconds (default 8 s). `null` = this Pi's reader is down;
  the backend then gives the approach the junction's `static_green_time`.
* `next_cycle_start`: start of the cycle the count is for (the end of the
  running cycle). `null` = this Pi has no schedule (first boot, missed plan);
  it repeats the request every `bootstrap_interval` (5 s) until it has one.
* Counts are 0–500. Only FASTag-equipped vehicles are counted.
* `ts` must be within ±120 s of the backend clock; `request_id` is single-use.

Backend handling:

* It collects the counts for one `next_cycle_start` until all four approaches
  have reported or 1.5 s after the first one, then plans the cycle. A missing
  approach counts as `null`.
* A count with `next_cycle_start: null` while the junction already has a
  running or scheduled cycle is answered by re-sending that Pi's plans for it;
  it never starts a parallel schedule. With no schedule at all, a new cycle
  starts 3 s later.
* A cycle never starts before the previous one ends.

### Plan (cloud → Pi, retained)

```json
{"v": 2, "junction_id": 1, "approach": 2, "plan_id": null, "mode": "adaptive",
 "cycle_start": 1764500007.0, "cycle_time": 108, "green_start": 37, "green_time": 15,
 "yellow_time": 5, "all_red_time": 2, "count_at": 101, "green_times": [30, 15, 20, 15],
 "issued_at": 1764500004.1, "expires_at": 1764500115.0, "sig": "..."}
```

* Times are seconds. `cycle_start`, `issued_at` and `expires_at` are epoch
  seconds; `green_start` and `count_at` are offsets from `cycle_start`.
* Approach `a` is green from `cycle_start + green_start` for `green_time`, then
  yellow for `yellow_time`, then red until the next cycle. With green times
  `g1..g4`: `green_start(a) = g1 + … + g(a-1) + (a-1)·(yellow + all_red)`,
  `cycle_time = g1 + … + g4 + 4·(yellow + all_red)`,
  `count_at = cycle_time − yellow − all_red` (start of approach 4's yellow),
  `expires_at = cycle_start + cycle_time`.
* `green_times` (all four) is informational.
* `mode`: `adaptive`, `manual` (operator override) or `fallback` (no sensor
  data at all).
* Limits: green 5–180 s, yellow 3–10 s, all-red 1–5 s.
* The Pi accepts a plan only if the signature is valid, `junction_id` and
  `approach` are its own, the slot fits inside the cycle, `now < expires_at`,
  and — for a cycle that has not started yet — it was issued no more than 5 s
  ago and not in the Pi's future by more than 1 s (otherwise the clocks
  disagree). It rejects a plan that overlaps a different cycle it already
  holds, and a changed plan for a cycle that has already started.

### Status / heartbeat (Pi → cloud, retained, LWT)

```json
{"v": 2, "junction_id": 1, "approach": 2, "device_id": "pi-j1-a2", "online": true,
 "ts": 1764500000, "firmware": "2.0.0", "state": "RUNNING", "signal": "GREEN",
 "reader_connected": true, "clock_synced": true, "lamp_fault": false, "fault": null,
 "cycle_start": 1764499899.0, "uptime_s": 86400, "sig": "..."}
```

`state`: `STARTING`, `RUNNING` (inside a schedule), `NO_PLAN` (holding red,
asking for a schedule), `CLOCK_UNSYNCED` (holding red), `FAULT` (latched red),
`STOPPED`. The backend marks a Pi offline after 90 s without a heartbeat and
raises one CRITICAL event when a Pi reports `FAULT`, `CLOCK_UNSYNCED` or a lamp
fault.

## Timeline of one cycle

```
cycle_start
 ├─ N green ─┤Y├AR┤─ S green ─┤Y├AR┤─ E green ─┤Y├AR┤─ W green ─┤ Y ├ AR ┤
                                                                ▲          ▲
                                         every Pi sends its count          next cycle_start
                                         (count_at)          backend sends the next plans
```

## Known limits

* If the internet or the backend is down, no new plans arrive and every
  approach ends up red once its schedule runs out. Keep the existing signal
  controller (or a local fallback) in place until a junction-local fallback
  exists.
* Emergency-vehicle pre-emption, pedestrian phases and protected turns are not
  part of this version.
