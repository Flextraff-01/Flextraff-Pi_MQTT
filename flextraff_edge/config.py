"""
Per-Pi configuration. One Pi serves one approach of one junction.

Loaded from a JSON file (default /etc/flextraff/edge.json, override with
FLEXTRAFF_CONFIG). Secrets can come from the environment instead of the file
(systemd EnvironmentFile): FLEXTRAFF_MQTT_PASSWORD, FLEXTRAFF_SIGNING_KEY.
See deploy/edge.example.json for every option.
"""

import json
import os
from dataclasses import dataclass, field
from typing import List, Optional

from .protocol import NUM_APPROACHES

APPROACH_NAMES = ["North", "South", "East", "West"]


@dataclass
class ReaderConfig:
    host: str
    port: int = 6000
    protocol: str = "r2000"         # "r2000" (framed, with antenna + RSSI) or "scan" (raw byte scan)
    antennas: Optional[List[int]] = None  # r2000: antennas that point at this approach (None = all)
    min_rssi: int = 0               # r2000: ignore reads weaker than this (zone gating)
    epc_bytes: int = 12             # scan mode: EPC length
    epc_headers: List[str] = field(default_factory=lambda: ["30", "34", "E2"])  # scan mode
    # Readers in command/answer mode only report tags when asked. Hex bytes sent
    # every `poll_interval` seconds, e.g. "A0040189 01D1" (R2000 real-time inventory).
    # Leave empty for readers that stream tags on their own; check the datasheet.
    poll_command_hex: str = ""
    poll_interval: float = 0.5
    # Mark the reader down if it sends nothing for this long (None = only on socket loss).
    # Set it when the reader sends heartbeats or polling replies even with no tags in range.
    idle_timeout: Optional[float] = None


@dataclass
class SignalPins:
    red: int
    yellow: int
    green: int


@dataclass
class EdgeConfig:
    junction_id: int
    approach: int                       # 1..4 = North, South, East, West
    signing_key: str
    reader: ReaderConfig
    device_id: str = ""
    env: str = "production"
    broker: str = "localhost"
    port: int = 8883
    tls: bool = True
    ca_file: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    presence_timeout: float = 8.0       # a tag is "queued" until unseen for this long
    heartbeat_seconds: int = 30
    bootstrap_interval: float = 5.0     # how often to ask for a schedule while this Pi has none
    # Hardware
    driver: str = "log"                 # "gpio" on the Pi, "log" for bench testing
    pins: Optional[SignalPins] = None
    lamp_fault_pin: Optional[int] = None  # input from the lamp current monitor
    # Green is never shown unless the system clock is NTP-synchronised: every Pi
    # of a junction runs the same wall-clock schedule, so clock agreement is what
    # keeps two approaches from being green at once.
    require_clock_sync: bool = True
    log_level: str = "INFO"
    firmware: str = "2.0.0"

    @property
    def topic_prefix(self) -> str:
        return f"flextraff/{self.env}"

    @property
    def approach_name(self) -> str:
        return APPROACH_NAMES[self.approach - 1]

    def validate(self) -> None:
        if self.junction_id <= 0:
            raise ValueError("junction_id must be positive")
        if not (1 <= self.approach <= NUM_APPROACHES):
            raise ValueError(f"approach must be 1..{NUM_APPROACHES}")
        if len(self.signing_key) < 32:
            raise ValueError("signing_key must be at least 32 characters")
        if self.env == "production" and not self.tls:
            raise ValueError("tls must be true in production")
        if self.env == "production" and not self.require_clock_sync:
            raise ValueError("require_clock_sync must be true in production")
        if self.driver not in ("gpio", "log"):
            raise ValueError("driver must be 'gpio' or 'log'")
        if self.driver == "gpio" and self.pins is None:
            raise ValueError("gpio driver needs pins {red, yellow, green}")
        if self.reader.protocol not in ("r2000", "scan"):
            raise ValueError("reader.protocol must be 'r2000' or 'scan'")
        if self.reader.poll_command_hex:
            bytes.fromhex(self.reader.poll_command_hex)  # raises ValueError if malformed


def load(path: Optional[str] = None) -> EdgeConfig:
    path = path or os.environ.get("FLEXTRAFF_CONFIG", "/etc/flextraff/edge.json")
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    raw["reader"] = ReaderConfig(**raw["reader"])
    if raw.get("pins"):
        raw["pins"] = SignalPins(**raw["pins"])
    if not raw.get("password"):
        raw["password"] = os.environ.get("FLEXTRAFF_MQTT_PASSWORD")
    raw["signing_key"] = os.environ.get("FLEXTRAFF_SIGNING_KEY") or raw.get("signing_key", "")
    if not raw.get("device_id"):
        raw["device_id"] = f"pi-j{raw.get('junction_id')}-a{raw.get('approach')}"
    cfg = EdgeConfig(**raw)
    cfg.validate()
    return cfg
