"""
Per-junction configuration (E13).

Loaded from a JSON file (default /etc/flextraff/edge.json, override with
FLEXTRAFF_CONFIG). Secrets can come from the environment instead of the file
(systemd EnvironmentFile): FLEXTRAFF_MQTT_PASSWORD, FLEXTRAFF_SIGNING_KEY.
See deploy/edge.example.json for every option.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class ReaderConfig:
    lane: int                       # 1..4 = North, South, East, West
    host: str
    port: int = 6000
    protocol: str = "r2000"         # "r2000" (framed, with antenna + RSSI) or "scan" (raw byte scan)
    antennas: Optional[List[int]] = None  # r2000: antennas that belong to this approach (None = all)
    min_rssi: int = 0               # r2000: ignore reads weaker than this (zone gating, E20)
    epc_bytes: int = 12             # scan mode: EPC length
    epc_headers: List[str] = field(default_factory=lambda: ["30", "34", "E2"])  # scan mode


@dataclass
class SignalPins:
    red: int
    yellow: int
    green: int


@dataclass
class EdgeConfig:
    junction_id: int
    device_id: str
    signing_key: str
    readers: List[ReaderConfig]
    env: str = "production"
    broker: str = "localhost"
    port: int = 8883
    tls: bool = True
    ca_file: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    # Signal timing on the edge
    all_red_seconds: int = 2
    fallback_green: List[int] = field(default_factory=lambda: [25, 25, 25, 25])
    fallback_yellow: int = 5
    plan_wait_seconds: float = 1.5      # how long to wait for a fresh plan after a request (E8)
    presence_timeout: float = 8.0       # a tag is "queued" until unseen for this long (E5)
    heartbeat_seconds: int = 30
    # Hardware
    driver: str = "log"                 # "gpio" on the Pi, "log" for bench testing
    pins: Dict[str, SignalPins] = field(default_factory=dict)       # lane "1".."4" -> pins
    lamp_fault_pin: Optional[int] = None  # input from the lamp current monitor (M14)
    state_dir: str = "/var/lib/flextraff"
    log_level: str = "INFO"
    firmware: str = "1.0.0"

    @property
    def topic_prefix(self) -> str:
        return f"flextraff/{self.env}"

    def validate(self) -> None:
        if self.junction_id <= 0:
            raise ValueError("junction_id must be positive")
        if len(self.signing_key) < 32:
            raise ValueError("signing_key must be at least 32 characters")
        if self.env == "production" and not self.tls:
            raise ValueError("tls must be true in production")
        lanes = [r.lane for r in self.readers]
        if any(lane not in (1, 2, 3, 4) for lane in lanes):
            raise ValueError("reader lane must be 1..4")
        if len(self.fallback_green) != 4 or not all(5 <= g <= 180 for g in self.fallback_green):
            raise ValueError("fallback_green must be four values between 5 and 180")
        if not (3 <= self.fallback_yellow <= 10) or not (1 <= self.all_red_seconds <= 5):
            raise ValueError("fallback_yellow must be 3..10 and all_red_seconds 1..5")
        if self.driver == "gpio" and set(self.pins) != {"1", "2", "3", "4"}:
            raise ValueError("gpio driver needs pins for lanes 1..4")


def load(path: Optional[str] = None) -> EdgeConfig:
    path = path or os.environ.get("FLEXTRAFF_CONFIG", "/etc/flextraff/edge.json")
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    raw["readers"] = [ReaderConfig(**r) for r in raw.get("readers", [])]
    raw["pins"] = {str(k): SignalPins(**v) for k, v in raw.get("pins", {}).items()}
    raw.setdefault("password", os.environ.get("FLEXTRAFF_MQTT_PASSWORD"))
    raw["signing_key"] = os.environ.get("FLEXTRAFF_SIGNING_KEY") or raw.get("signing_key", "")
    raw.setdefault("device_id", f"pi-j{raw.get('junction_id')}")
    cfg = EdgeConfig(**raw)
    cfg.validate()
    return cfg
