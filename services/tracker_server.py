"""
The tracker port: where SIM-card GPS trackers (GT06, H02 ... see services/gsm_protocols.py)
connect over mobile data. They don't speak HTTP, so they can't use /api/device/location like
the ESP32 boxes: each tracker opens a plain TCP connection to <server>:TRACKER_PORT (5023) and
keeps it open, sending positions, heartbeats and alarms.

  * A tracker is known by its IMEI. An unknown IMEI is listed in the backend under
    "Boxes asking to join"; after the admin approves it, its positions move its bus.
  * Positions go through exactly the same live tracking as the ESP32 boxes
    (services/device_positions.py), so every map shows them the same way.
  * The backend can send commands back on the open connection (locate now, report interval,
    reboot, engine cut / restore, or any text command).
  * Data in a protocol BusPlus doesn't know is kept (first bytes, in hex) so it can be added.

It runs inside the BusPlus process (one thread per tracker; gunicorn's gevent worker turns
those into cheap green threads), because live bus data lives in that process's memory.
"""

import contextlib
import socket
import socketserver
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from content import rules
from models.device import GSM
from services import devices, gsm_protocols
from services.device_positions import apply_position, usable_fix_time

RECEIVE_BYTES = 4096
MAX_BUFFER = 16_384
UNKNOWN_KEEP = 10                # unrecognised connections remembered for the backend
LOGIN_TIMEOUT_S = 60             # a connection must say who it is (IMEI) within this time
MAX_CONNECTIONS = 300            # more open connections than this are refused (protects the server)


@dataclass
class Connection:
    """One open tracker connection."""
    sock: socket.socket
    ip: str
    protocol: str | None = None
    imei: str | None = None
    opened: float = field(default_factory=time.time)
    serial: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def send(self, data: bytes) -> bool:
        with self.lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                return False


class TrackerServer:
    """The tracker port and every open tracker connection (one instance per process)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_imei: dict[str, Connection] = {}
        self._unknown: deque = deque(maxlen=UNKNOWN_KEEP)
        self._server: socketserver.ThreadingTCPServer | None = None
        self._open = 0
        self.port = 0

    # =====================================================================
    # Start / stop
    # =====================================================================
    def start(self, host: str, port: int) -> bool:
        """Listen on host:port in the background. False if the port can't be opened (already in use ...)."""
        if self._server is not None:
            return True
        self._unknown.clear()
        tracker = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                tracker.serve(self.request, self.client_address[0])

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        try:
            self._server = Server((host, port), Handler)
        except OSError:
            return False
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True, name="tracker-port").start()
        return True

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # =====================================================================
    # One tracker connection
    # =====================================================================
    def serve(self, sock: socket.socket, ip: str) -> None:
        """Read everything a tracker sends until it hangs up (or is silent for TRACKER_IDLE_TIMEOUT_S)."""
        with self._lock:
            if self._open >= MAX_CONNECTIONS:
                with contextlib.suppress(OSError):
                    sock.close()
                return
            self._open += 1
        sock.settimeout(LOGIN_TIMEOUT_S)          # until it has said who it is
        conn = Connection(sock=sock, ip=ip)
        buffer = b""
        try:
            while True:
                try:
                    chunk = sock.recv(RECEIVE_BYTES)
                except (TimeoutError, OSError):
                    break
                if not chunk:
                    break
                buffer += chunk
                if conn.protocol is None:
                    conn.protocol = gsm_protocols.detect(buffer)
                    if conn.protocol == gsm_protocols.UNKNOWN:
                        self._note_unknown(ip, buffer)
                        break
                    if conn.protocol is None:
                        continue
                decoded = (gsm_protocols.gt06_decode(buffer) if conn.protocol == gsm_protocols.GT06
                           else gsm_protocols.h02_decode(buffer))
                buffer = decoded.rest[-MAX_BUFFER:]
                for reply in decoded.replies:
                    conn.send(reply)
                for reading in decoded.readings:
                    if not self.handle_reading(conn, reading):
                        return                   # rejected tracker: hang up
        finally:
            with self._lock:
                self._open -= 1
            self._forget(conn)
            with contextlib.suppress(OSError):
                sock.close()

    def handle_reading(self, conn: Connection, reading: gsm_protocols.Reading) -> bool:
        """Act on one reading from a tracker. False: close the connection."""
        if reading.imei and conn.imei != reading.imei:
            conn.imei = reading.imei
            with contextlib.suppress(OSError):
                conn.sock.settimeout(rules.TRACKER_IDLE_TIMEOUT_S)
            with self._lock:
                old = self._by_imei.get(reading.imei)
                self._by_imei[reading.imei] = conn
            if old is not None and old is not conn:
                with contextlib.suppress(OSError):
                    old.sock.close()            # the tracker reconnected: drop its old line
        if not conn.imei:
            return True                          # GT06 sends its IMEI first; ignore anything before it
        device = devices.by_imei(conn.imei)
        if device is None:
            if devices.tracker_rejected(conn.imei):
                return False
            devices.tracker_asks_to_join(conn.imei, conn.protocol or "", conn.ip)
            return True

        device.protocol = conn.protocol or device.protocol
        device.connected = True
        device.last_ip = conn.ip
        device.last_seen_ts = time.time()
        device.note_tracker_health(reading)
        if reading.kind == "reply":
            device.last_reply, device.last_reply_ts = reading.text or "", time.time()
        if reading.kind in ("position", "alarm"):
            device.reports += 1
            fix_time = usable_fix_time(reading.fix_time, None)
            usable = reading.has_fix and reading.latitude is not None
            if usable:
                device.last_fix_ts = time.time()
            accuracy = None
            if reading.satellites:
                accuracy = 10.0 if reading.satellites >= 7 else 20.0 if reading.satellites >= 5 else 40.0
            apply_position(device, usable, reading.latitude, reading.longitude, speed_kmh=reading.speed_kmh,
                           heading_deg=reading.heading_deg, accuracy_m=accuracy, fix_time=fix_time)
        return True

    def _forget(self, conn: Connection) -> None:
        if not conn.imei:
            return
        with self._lock:
            if self._by_imei.get(conn.imei) is conn:
                del self._by_imei[conn.imei]
                device = devices.by_imei(conn.imei)
                if device is not None:
                    device.connected = False

    def _note_unknown(self, ip: str, data: bytes) -> None:
        text = data[:48]
        printable = all(32 <= b < 127 for b in text)
        self._unknown.appendleft({"ts": round(time.time(), 1), "ip": ip,
                                  "data": text.decode("ascii") if printable else text.hex(" ")})

    # =====================================================================
    # For the backend
    # =====================================================================
    def is_connected(self, imei: str | None) -> bool:
        with self._lock:
            return bool(imei) and imei in self._by_imei

    def unknown_connections(self) -> list[dict]:
        """Recent connections in a protocol BusPlus doesn't know (newest first)."""
        return list(self._unknown)

    def send_command(self, device, action: str, value: str = "") -> tuple[bool, str]:
        """
        Send a backend action to a SIM tracker over its open connection.
        Returns (sent, the command text). Not sent: not connected, or the protocol can't do that.
        """
        if device.kind != GSM or not device.imei:
            return False, ""
        with self._lock:
            conn = self._by_imei.get(device.imei)
        if conn is None:
            return False, ""
        conn.serial = (conn.serial + 1) % 0xFFFF
        data = gsm_protocols.command_bytes(conn.protocol or "", device.imei, action, value, conn.serial,
                                           texts=rules.TRACKER_COMMANDS)
        if data is None:
            return False, ""
        text = _command_text(conn.protocol, action, value)
        if not conn.send(data):
            return False, text
        device.last_command, device.last_command_ts = text, time.time()
        return True, text


def _command_text(protocol: str | None, action: str, value: str) -> str:
    """The readable command, for the backend's "last command" line."""
    if protocol == gsm_protocols.GT06:
        if action == "custom":
            return value
        if action == "interval":
            return rules.TRACKER_COMMANDS["interval"].format(seconds=value)
        return rules.TRACKER_COMMANDS.get(action, action)
    return f"{action} {value}".strip()
