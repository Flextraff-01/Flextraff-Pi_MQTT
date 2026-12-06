"""
RFID reader connection and frame parsing (one reader per Pi).

Two parsers:

* ``R2000Parser`` for the common Impinj-R2000-based UHF readers ("A0"
  protocol): frame = 0xA0, len, address, cmd, data..., checksum, where len
  counts the bytes after itself and checksum is the two's complement of the
  sum of all preceding bytes. Real-time inventory replies (cmd 0x89) carry
  FreqAnt, PC(2), EPC(n), RSSI. Antenna and RSSI let each approach accept only
  its own antennas and nearby tags.
* ``ScanParser`` for readers that stream bare EPCs: byte-aligned search for a
  configured header byte, fixed EPC length, partial frames kept across recv()
  calls. Check the reader's datasheet and prefer a framed protocol.

Both keep unparsed bytes between recv() calls so frames split across TCP
segments are handled, and cap the buffer so garbage cannot grow it.
"""

import binascii
import logging
import socket
import threading
import time
from typing import Callable, List, Optional, Tuple

from .config import ReaderConfig

logger = logging.getLogger(__name__)

MAX_BUFFER = 8192
Read = Tuple[str, Optional[int], Optional[int]]  # (epc_hex, antenna, rssi)


class R2000Parser:
    HEADER = 0xA0
    CMD_REALTIME_INVENTORY = 0x89

    def __init__(self) -> None:
        self.buf = bytearray()
        self.bad_frames = 0

    def feed(self, data: bytes) -> List[Read]:
        self.buf.extend(data)
        reads: List[Read] = []
        while True:
            start = self.buf.find(bytes([self.HEADER]))
            if start < 0:
                self.buf.clear()
                break
            if start:
                del self.buf[:start]
            if len(self.buf) < 2:
                break
            length = self.buf[1]
            total = 2 + length
            if length < 3:
                del self.buf[:1]
                continue
            if len(self.buf) < total:
                break  # wait for the rest of the frame
            frame = bytes(self.buf[:total])
            if (sum(frame[:-1]) + frame[-1]) & 0xFF != 0:
                self.bad_frames += 1
                del self.buf[:1]  # resynchronise on the next header byte
                continue
            del self.buf[:total]
            read = self._parse(frame)
            if read:
                reads.append(read)
        if len(self.buf) > MAX_BUFFER:
            self.buf.clear()
        return reads

    def _parse(self, frame: bytes) -> Optional[Read]:
        cmd = frame[3]
        data = frame[4:-1]
        # Inventory reply: FreqAnt(1) PC(2) EPC(>=4) RSSI(1). Shorter = status/summary frame.
        if cmd != self.CMD_REALTIME_INVENTORY or len(data) < 1 + 2 + 4 + 1:
            return None
        antenna = (data[0] & 0x03) + 1
        epc = data[3:-1]
        rssi = data[-1]
        return binascii.hexlify(epc).decode().upper(), antenna, rssi


class ScanParser:
    def __init__(self, epc_bytes: int, headers: List[str]) -> None:
        self.epc_bytes = epc_bytes
        self.headers = {int(h, 16) for h in headers}
        self.buf = bytearray()

    def feed(self, data: bytes) -> List[Read]:
        self.buf.extend(data)
        reads: List[Read] = []
        i = 0
        while i + self.epc_bytes <= len(self.buf):
            if self.buf[i] in self.headers:
                epc = bytes(self.buf[i:i + self.epc_bytes])
                if len(set(epc)) > 2:  # reject padding / runs of one byte
                    reads.append((binascii.hexlify(epc).decode().upper(), None, None))
                    i += self.epc_bytes
                    continue
            i += 1
        del self.buf[:i]  # keep a possible partial EPC for the next recv()
        if len(self.buf) > MAX_BUFFER:
            self.buf.clear()
        return reads


def make_parser(cfg: ReaderConfig):
    if cfg.protocol == "r2000":
        return R2000Parser()
    if cfg.protocol == "scan":
        return ScanParser(cfg.epc_bytes, cfg.epc_headers)
    raise ValueError(f"unknown reader protocol {cfg.protocol!r}")


def accept(cfg: ReaderConfig, antenna: Optional[int], rssi: Optional[int]) -> bool:
    if cfg.antennas is not None and antenna is not None and antenna not in cfg.antennas:
        return False
    if rssi is not None and rssi < cfg.min_rssi:
        return False
    return True


class ReaderWorker(threading.Thread):
    """Keeps the TCP connection to this approach's reader alive and feeds tag reads to `on_tag`."""

    def __init__(self, cfg: ReaderConfig, on_tag: Callable[[str], None], stop: threading.Event,
                 clock: Callable[[], float] = time.monotonic):
        super().__init__(name="reader", daemon=True)
        self.cfg = cfg
        self.on_tag = on_tag
        self.stop_event = stop
        self.clock = clock
        self.connected = False
        self.last_data = 0.0
        self._poll = bytes.fromhex(cfg.poll_command_hex) if cfg.poll_command_hex else b""

    @property
    def healthy(self) -> bool:
        """Connected, and (when an idle timeout is set) still sending data."""
        if not self.connected:
            return False
        if self.cfg.idle_timeout is None:
            return True
        return self.clock() - self.last_data <= self.cfg.idle_timeout

    def run(self) -> None:
        backoff = 1.0
        while not self.stop_event.is_set():
            try:
                with socket.create_connection((self.cfg.host, self.cfg.port), timeout=5) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    sock.settimeout(min(1.0, self.cfg.poll_interval) if self._poll else 1.0)
                    self.connected = True
                    self.last_data = self.clock()
                    backoff = 1.0
                    logger.info("Reader connected to %s:%s", self.cfg.host, self.cfg.port)
                    self._pump(sock)
            except OSError as exc:
                logger.warning("Reader %s:%s: %s", self.cfg.host, self.cfg.port, exc)
            finally:
                if self.connected:
                    logger.warning("Reader disconnected")
                self.connected = False
            # Exponential backoff, but wake immediately on shutdown
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, 60)

    def _pump(self, sock: socket.socket) -> None:
        parser = make_parser(self.cfg)
        next_poll = 0.0
        while not self.stop_event.is_set():
            if self._poll and self.clock() >= next_poll:
                sock.sendall(self._poll)  # command/answer readers report tags only when asked
                next_poll = self.clock() + self.cfg.poll_interval
            if self.cfg.idle_timeout is not None and self.clock() - self.last_data > 3 * self.cfg.idle_timeout:
                logger.warning("Reader silent for %.0fs, reconnecting", self.clock() - self.last_data)
                return
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                return  # peer closed the connection -> reconnect instead of spinning
            self.last_data = self.clock()
            for epc, antenna, rssi in parser.feed(data):
                if accept(self.cfg, antenna, rssi):
                    self.on_tag(epc)
