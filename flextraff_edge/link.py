"""
MQTT link to the cloud (E4, E8, E11, E12, E18, M8).

* paho-mqtt 2.x API (CallbackAPIVersion.VERSION2), pinned in requirements.txt.
* connect_async + loop_start: the Pi boots and runs its signals even when the
  network or broker is down, and reconnects on its own.
* Fixed client id per device and a persistent session.
* Retained, signed status with a Last Will so the backend sees the Pi go
  offline; a heartbeat every `heartbeat_seconds`.
* Plans are accepted only when signed with this junction's key, for this
  junction, unexpired and not older than the last accepted plan.
"""

import json
import logging
import ssl
import threading
import time
import uuid
from typing import Callable, List, Optional

import paho.mqtt.client as mqtt

from . import protocol
from .config import EdgeConfig
from .controller import PlanStore

logger = logging.getLogger(__name__)


class CloudLink:
    def __init__(self, cfg: EdgeConfig, plans: PlanStore, status: Callable[[], dict]) -> None:
        self.cfg = cfg
        self.plans = plans
        self.status = status
        self.seq = 0
        self._lock = threading.Lock()
        self.prefix = cfg.topic_prefix
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=cfg.device_id, clean_session=False,
            protocol=mqtt.MQTTv311,
        )
        if cfg.username:
            self.client.username_pw_set(cfg.username, cfg.password)
        if cfg.tls:
            self.client.tls_set(ca_certs=cfg.ca_file, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        will = protocol.sign({
            "v": 1, "junction_id": cfg.junction_id, "device_id": cfg.device_id, "online": False,
            "ts": time.time(), "state": "STOPPED",
        }, cfg.signing_key)
        self.client.will_set(self._topic("status"), json.dumps(will), qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _topic(self, kind: str) -> str:
        return protocol.topic(self.prefix, self.cfg.junction_id, kind)

    # ── lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        logger.info("Connecting to MQTT %s:%s (tls=%s, prefix=%s)",
                    self.cfg.broker, self.cfg.port, self.cfg.tls, self.prefix)
        self.client.connect_async(self.cfg.broker, self.cfg.port, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            self.publish_status(online=False)
            self.client.disconnect()
        finally:
            self.client.loop_stop()

    @property
    def connected(self) -> bool:
        return self.client.is_connected()

    # ── callbacks ────────────────────────────────────────────────────────────

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            logger.error("MQTT connect refused: %s", reason_code)
            return
        logger.info("MQTT connected")
        client.subscribe(self._topic("plan"), qos=1)
        self.publish_status(online=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        logger.warning("MQTT disconnected: %s", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        try:
            message = json.loads(msg.payload.decode("utf-8")) if msg.payload else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed plan message")
            return
        plan = protocol.validate_plan(message, self.cfg.junction_id, self.cfg.signing_key) if message else None
        if plan is None:
            logger.warning("Ignoring plan that failed validation (signature, junction, bounds or expiry)")
            return
        if self.plans.offer(plan):
            logger.info("Plan accepted: mode=%s green=%s yellow=%s", plan["mode"], plan["green_times"],
                        plan["yellow_time"])

    # ── outbound ─────────────────────────────────────────────────────────────

    def request_plan(self, lane_counts: List[Optional[int]]) -> bool:
        """Publish a plan request. Returns False if offline so the caller does not wait (E8)."""
        if not self.connected:
            return False
        with self._lock:
            self.seq += 1
            seq = self.seq
        message = protocol.sign({
            "v": 1, "junction_id": self.cfg.junction_id, "device_id": self.cfg.device_id,
            "request_id": uuid.uuid4().hex, "seq": seq, "ts": time.time(), "lane_counts": lane_counts,
        }, self.cfg.signing_key)
        info = self.client.publish(self._topic("request"), json.dumps(message), qos=1)
        return info.rc == mqtt.MQTT_ERR_SUCCESS

    def publish_status(self, online: bool = True) -> None:
        body = {"v": 1, "junction_id": self.cfg.junction_id, "device_id": self.cfg.device_id,
                "online": online, "ts": time.time(), "firmware": self.cfg.firmware, **self.status()}
        if not online:
            body["state"] = "STOPPED"
        self.client.publish(self._topic("status"), json.dumps(protocol.sign(body, self.cfg.signing_key)),
                            qos=1, retain=True)
