# FlexTraff junction edge controller

Runs on the Raspberry Pi at a junction. It reads one UHF RFID reader per
approach, drives the signal lamps, and asks the FlexTraff backend for adaptive
green times over MQTT.

The Pi **owns the signal sequence**. The cloud only advises green times; when
no fresh, correctly signed plan is available the Pi runs its local fixed-time
plan, so the junction keeps working with no network.

## What it does

```
for each approach North, South, East, West:
    GREEN  (seconds from the newest valid plan, else the local fallback plan)
    YELLOW
    ALL-RED  -> sends a plan request with the current queue per approach
```

* **Phase controller** (`controller.py`): one approach non-red at a time,
  enforced by a software conflict monitor that checks every command and reads
  the outputs back. A conflict, a read-back mismatch, a lamp fault input or any
  software error puts the junction into **flash** (all approaches flashing
  yellow) until a technician restarts the service. Install a hardware conflict
  monitor / relay interlock as well; software alone is not a safety case.
* **Queue counting** (`presence.py`): a tag counts as queued on an approach
  from its first read until it has not been read for `presence_timeout`
  seconds. Waiting vehicles are counted every phase; vehicles driving through
  on green drop out. Raw EPCs are replaced by a keyed hash and never logged.
* **Readers** (`reader.py`): reconnect with backoff, treat a closed socket as a
  disconnect, parse framed R2000 replies with checksum, antenna and RSSI so each
  approach accepts only its own antennas and nearby tags. A raw byte-scan mode
  exists for readers that stream bare EPCs; check the reader datasheet first.
* **Cloud link** (`link.py`): MQTT over TLS with per-device credentials, fixed
  client id, retained signed heartbeat with Last Will, HMAC-signed requests,
  and plan validation (signature, junction, bounds, expiry, ordering).
* **systemd**: `Type=notify` with `WatchdogSec`; the watchdog is fed only while
  the phase controller is ticking.

Protocol: [docs/MQTT_PROTOCOL.md](docs/MQTT_PROTOCOL.md) (identical copy in the
backend repository).

## Install on a Pi

```bash
git clone <this repo> && cd Flextraff-Pi_MQTT-manan
sudo sh deploy/install.sh
sudo nano /etc/flextraff/edge.json     # junction id, readers, GPIO pins, broker
sudo nano /etc/flextraff/edge.env      # MQTT password and signing key
sudo systemctl restart flextraff-edge
journalctl -u flextraff-edge -f
```

All options are in `deploy/edge.example.json`. Set `"driver": "log"` to bench
test without lamps: the commanded signal states are written to the log.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest
ruff check .
```

## Limitations

* RFID only sees FASTag-equipped vehicles; two-wheelers, autos and untagged
  vehicles need another sensor.
* Lane attribution depends on antenna placement and the RSSI threshold; tune
  `antennas` and `min_rssi` per site.
* Four approaches, one phase each. No protected turns, pedestrian phases or
  emergency pre-emption.
* No over-the-air update mechanism; update with `git pull` and
  `deploy/install.sh`.
