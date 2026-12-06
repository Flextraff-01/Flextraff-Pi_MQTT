"""
MQTT link from this Pi to the cloud (protocol v2).

* paho-mqtt 2.x API (CallbackAPIVersion.VERSION2), pinned in requirements.txt.
* connect_async + loop_start: the Pi boots even when the network or broker is
  down, and reconnects on its own.
* Fixed client id per device (pi-j<junction>-a<approach>) and a persistent session.
* Publishes only this approach's count and status; subscribes only to this
  approach's plan topic.
* Retained, signed status with a Last Will so the backend sees the Pi go offline.
* Plans are accepted only when signed, for this junction and approach,
  consistent, not stale and not overlapping a cycle already accepted.
"""

import json
import logging
import ssl
import threading
import time
import uuid
from typing import Callable, Optional

import paho.mqtt.client as mqtt

from . import protocol
from .config import EdgeConfig
from .controller import PlanBook

logger = logging.getLogger(__name__)


class CloudLink:
    def __init__(self, cfg: EdgeConfig, plans: PlanBook, count: Callable[[], Optional[int]],
                 status: Callable[[], dict]) -> None:
        self.cfg = cfg
        self.plans = plans
        self.count = count        # this approach's queue now, None if the reader is down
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
        will = protocol.sign(self._identity(online=False, state="STOPPED"), cfg.signing_key)
        self.client.will_set(self._topic("status"), json.dumps(will), qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _topic(self, kind: str) -> str:
        return protocol.topic(self.prefix, self.cfg.junction_id, self.cfg.approach, kind)

    def _identity(self, **extra) -> dict:
        return {"v": protocol.PROTOCOL_VERSION, "junction_id": self.cfg.junction_id,
                "approach": self.cfg.approach, "device_id": self.cfg.device_id, "ts": time.time(), **extra}

    # ── lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        logger.info("Connecting to MQTT %s:%s (tls=%s, prefix=%s)",
                    self.cfg.broker, self.cfg.port, self.cfg.tls, self.prefix)
        self.client.connect_async(self.cfg.broker, self.cfg.port, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            if self.connected:
                self.publish_status(online=False).wait_for_publish(timeout=2)
            self.client.disconnect()
        except (RuntimeError, ValueError):
            pass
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
        if not msg.payload:
            return  # retained plan cleared
        try:
            message = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed plan message")
            return
        self.accept_plan(message, time.time())

    def accept_plan(self, message: object, now: float) -> bool:
        plan = protocol.validate_plan(message, self.cfg.junction_id, self.cfg.approach, self.cfg.signing_key, now)
        if plan is None:
            logger.warning("Ignoring plan that failed validation (signature, approach, timing, clock or expiry)")
            return False
        if not self.plans.offer(plan, now):
            return False
        logger.info("Plan accepted: cycle %.1f (%s) green %ss from +%.0fs, yellow %ss",
                    plan.cycle_start, plan.mode, plan.green_time, plan.green_start, plan.yellow_time)
        return True

    # ── outbound ─────────────────────────────────────────────────────────────

    def send_count(self, next_cycle_start: Optional[float]) -> bool:
        """Publish this approach's queue for the next cycle (None = this Pi has no schedule yet)."""
        if not self.connected:
            return False
        with self._lock:
            self.seq += 1
            seq = self.seq
        count = self.count()
        message = protocol.count_request(
            junction_id=self.cfg.junction_id, approach=self.cfg.approach, device_id=self.cfg.device_id,
            request_id=uuid.uuid4().hex, seq=seq, ts=time.time(), count=count,
            next_cycle_start=next_cycle_start, key=self.cfg.signing_key,
        )
        info = self.client.publish(self._topic("count"), json.dumps(message), qos=1)
        logger.info("Count sent: %s for cycle %s", count, next_cycle_start if next_cycle_start else "(new)")
        return info.rc == mqtt.MQTT_ERR_SUCCESS

    def publish_status(self, online: bool = True) -> mqtt.MQTTMessageInfo:
        body = self._identity(online=online, firmware=self.cfg.firmware, **self.status())
        if not online:
            body["state"] = "STOPPED"
        return self.client.publish(self._topic("status"), json.dumps(protocol.sign(body, self.cfg.signing_key)),
                                   qos=1, retain=True)
