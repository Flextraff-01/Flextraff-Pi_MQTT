# FlexTraff edge controller (one Pi per approach)

Runs on the Raspberry Pi of one approach of a junction. Each Pi has its own
UHF RFID reader and the red/yellow/green lamps of its own approach. It sends
its own queue count to the FlexTraff backend over MQTT and receives its own
green time, as a slot in the junction's cycle.

## How a cycle works

```
approaches run in order North(1) -> South(2) -> East(3) -> West(4)

each approach:  GREEN (its own green time) -> YELLOW -> ALL-RED

when West's yellow starts, every Pi sends its queue count
the backend combines the four counts and sends each Pi its slot in the next cycle
```

The backend schedules each cycle in wall-clock time, so every Pi of the
junction follows the same timetable and the slots never overlap.

* **Signal controller** (`controller.py`): shows green only inside the slot of
  a valid signed plan and only while the system clock is NTP-synchronised.
  With no plan for the current moment the approach shows **red**, which never
  conflicts with another approach. Green always ends through yellow (≥ 3 s),
  and red lasts at least the all-red time before the next green, including
  after a reboot. A lamp fault input or a read-back mismatch latches the
  approach to red until a technician restarts the service.
* **Queue counting** (`presence.py`): a tag counts as queued from its first
  read until it has not been read for `presence_timeout` seconds. Raw EPCs are
  replaced by a keyed hash and never logged.
* **Reader** (`reader.py`): reconnects with backoff, parses framed R2000
  replies (checksum, antenna, RSSI) or raw EPC streams. For readers that only
  report tags when asked, set `poll_command_hex`; set `idle_timeout` so a
  silent reader is reported as down (`count: null`) instead of as an empty
  approach.
* **Cloud link** (`link.py`): MQTT over TLS with per-Pi credentials, fixed
  client id `pi-j<junction>-a<approach>`, retained signed status with Last
  Will (sent every 30 s and on every state change), signed counts, and plan
  validation (signature, junction, approach, timing, clock skew, expiry,
  overlap).
* **systemd**: `Type=notify` with `WatchdogSec`, started after
  `time-sync.target`; the watchdog is fed only while the controller is ticking.

Protocol: [docs/MQTT_PROTOCOL.md](docs/MQTT_PROTOCOL.md) (identical copy in the
backend repository).

## Install on a Pi

```bash
git clone <this repo> && cd Flextraff-Pi_MQTT-manan
sudo sh deploy/install.sh
sudo nano /etc/flextraff/edge.json     # junction_id, approach (1-4), reader, GPIO pins, broker
sudo nano /etc/flextraff/edge.env      # MQTT password and signing key
sudo systemctl restart flextraff-edge
journalctl -u flextraff-edge -f
```

Repeat on each of the four Pis with `approach` 1, 2, 3 and 4. All options are
in `deploy/edge.example.json`. Set `"driver": "log"` to bench test without
lamps: the commanded signal is written to the log.

Check the clock on every Pi before connecting lamps:

```bash
timedatectl show -p NTPSynchronized --value   # must print "yes"
```

To try a whole junction without hardware, run the backend's
`scripts/edge_simulator.py`, which plays the four Pis.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest
ruff check .
```

## Limitations

* The junction depends on the backend for its schedule. If the internet or the
  backend is down, every approach ends up red once its last plan runs out.
  Keep the existing signal controller in place, or add a junction-local
  fallback, before the Pis switch lamps on their own.
* Four separate Pis cannot see each other's lamps. Install a hardware conflict
  monitor / relay interlock across the junction.
* RFID only sees FASTag-equipped vehicles; two-wheelers, autos and untagged
  vehicles need another sensor.
* Lane attribution depends on antenna placement and the RSSI threshold; tune
  `antennas` and `min_rssi` per site.
* No emergency-vehicle pre-emption, pedestrian phases or protected turns yet.
* No over-the-air update mechanism; update with `git pull` and
  `deploy/install.sh`.
