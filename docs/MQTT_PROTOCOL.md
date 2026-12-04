# FlexTraff edge ↔ cloud protocol, version 1

This is the single contract between a junction controller (Raspberry Pi) and the
backend. The same file is in both repositories; change both together and bump
`v` for incompatible changes.

Implementations:
* backend: `app/services/mqtt_protocol.py`, `app/services/mqtt_handler.py`
* edge: `flextraff_edge/protocol.py`, `flextraff_edge/link.py` (this repository)

## Topology

One controller per junction (a single Pi with one RFID reader per approach).
The controller **owns the signal phases**: sequencing, yellow, all-red
clearance, conflict monitoring and the fail-safe state all run on the edge.
The cloud only sends an *advisory plan* (green seconds per approach). If no
fresh, correctly signed plan is available the controller runs its local
fixed-time plan, so control never depends on the internet.

## Topics

`{prefix}` is `flextraff/<environment>` (`flextraff/production`,
`flextraff/staging`, `flextraff/development`). Environments never share topics.

| Topic | Direction | QoS | Retained | Purpose |
|---|---|---|---|---|
| `{prefix}/junction/{id}/request` | edge → cloud | 1 | no | plan request with queue counts, sent at every phase change |
| `{prefix}/junction/{id}/plan` | cloud → edge | 1 | **yes** | signed plan; retained so a rebooted controller gets it at once |
| `{prefix}/junction/{id}/status` | edge → cloud | 1 | **yes** | heartbeat every 30 s; also the MQTT Last Will (`online: false`) |
| `{prefix}/backend/status` | cloud | 1 | yes | backend online flag |

Broker requirements (production): TLS (port 8883), a username/password per
device, and an ACL that lets device `pi-j{id}` publish only to
`{prefix}/junction/{id}/request|status` and subscribe only to
`{prefix}/junction/{id}/plan`. The backend user may subscribe to
`{prefix}/junction/+/request|status` and publish to `{prefix}/junction/+/plan`.

## Signing

Every message has a `sig` field: lowercase hex HMAC-SHA256 over the canonical
JSON of the message **without** `sig` — keys sorted, separators `,` and `:`
(no spaces), UTF-8, non-ASCII kept as is (`json.dumps(body, sort_keys=True,
separators=(",", ":"), ensure_ascii=False)`).

The key is per junction (`MQTT_DEVICE_KEYS` on the backend, `signing_key` in
the edge config); `MQTT_SIGNING_KEY` is the shared default. Unsigned or
wrongly signed messages are dropped.

## Messages

### Plan request (edge → cloud)

```json
{"v": 1, "junction_id": 1, "device_id": "pi-j1", "request_id": "6f1c...", "seq": 812,
 "ts": 1764500000.25, "lane_counts": [12, 4, null, 0], "sig": "..."}
```

* `lane_counts[i]` is the **queue snapshot** for approach i+1 (North, South,
  East, West): the number of distinct tagged vehicles currently present on that
  approach. A vehicle is present from its first read until it has not been read
  for `presence_timeout` seconds (default 8 s). Counts are taken for approaches
  that are **not green**; the approach that is green reports its residual queue.
  Vehicles moving through on green therefore do not inflate demand.
* `null` means that approach's reader is down. The cloud then gives that
  approach the junction's `static_green_time` and allocates the rest around it.
* Counts are 0–500. Only FASTag-equipped vehicles are counted; untagged
  vehicles, two-wheelers and autos are invisible to RFID and need another
  sensor.
* `ts` must be within ±120 s of the backend clock; `request_id` is single-use.

### Plan (cloud → edge, retained)

```json
{"v": 1, "junction_id": 1, "request_id": "6f1c...", "plan_id": null,
 "mode": "adaptive", "green_times": [38, 15, 25, 15], "yellow_time": 5,
 "all_red_time": 2, "cycle_time": 121, "issued_at": 1764500000,
 "expires_at": 1764500300,
 "fallback": {"green_times": [25, 25, 25, 25], "yellow_time": 5}, "sig": "..."}
```

* `mode`: `adaptive`, `manual` (operator override, always time-limited) or
  `fallback` (no sensor data at all).
* `cycle_time` is wall-clock: greens + 4 × (yellow + all-red).
* The edge uses a plan only if the signature is valid, `now < expires_at`, and
  `issued_at` is not older than the last plan it accepted. A plan that answers
  the controller's own `request_id` is preferred; the retained plan is used
  after a reboot.
* The edge stores `fallback` locally and uses it whenever it has no valid plan.

### Status / heartbeat (edge → cloud, retained, LWT)

```json
{"v": 1, "junction_id": 1, "device_id": "pi-j1", "online": true, "ts": 1764500000,
 "firmware": "1.0.0", "state": "RUNNING",
 "readers": [{"lane": 1, "connected": true}, {"lane": 2, "connected": false}],
 "lamp_fault": false, "conflict": false, "uptime_s": 86400, "sig": "..."}
```

`state`: `STARTING`, `RUNNING` (using cloud plans), `FALLBACK` (local plan),
`FLASH` / `ALL_RED` (fault states), `STOPPED`. The backend marks a controller
offline after 90 s without a heartbeat and raises a CRITICAL log on any lamp
fault, conflict or fault state.

## Timing on the edge

```
for each approach in N, S, E, W:
    GREEN  green_times[i]   (from the newest valid plan at the start of this phase)
    YELLOW yellow_time
    ALL-RED all_red_time    (every approach red)
    -> publish a plan request with the current queue snapshot
```

Because a request is sent at every phase change, the green for each approach is
decided just before it starts, not up to a whole cycle earlier.
