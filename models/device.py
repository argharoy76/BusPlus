"""
A GPS tracker fitted to a bus. Two kinds:
  * "esp32": an ESP32 with a NEO-6M GPS module (see firmware/), reporting over Wi-Fi with a key
  * "gsm":   a SIM-card GPS tracker (e.g. the Little Spark IoT box), reporting over mobile data to the
             tracker port, known by its IMEI (see services/tracker_server.py)

The setup part (name, which bus, the hash of its secret key) is saved in the
`gps_devices` table. The live part (last report, satellites, signal ...) only lives
in memory and is refreshed by every report the device sends.
"""

import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from content import rules
from models.records import GpsDeviceRecord

# What the admin panel shows for a device (see GpsDevice.status)
NEVER = "never"          # has not reported since the server started
OFFLINE = "offline"      # nothing heard for DEVICE_OFFLINE_SECONDS
NO_FIX = "no_fix"        # reporting, but the GPS has no position yet (searching for satellites)
ONLINE = "online"        # reporting good positions

ESP32 = "esp32"
GSM = "gsm"
DEVICE_KINDS = (ESP32, GSM)


@dataclass
class GpsDevice:
    """One tracker box: its setup (saved in the database) and its latest report (memory only)."""
    # ---- set up by the admin (saved in the database) ----
    device_id: str                       # e.g. "GPS-01"
    name: str                            # e.g. "Tracker in Bus #01"
    key_hash: str                        # sha256 of the secret key (the key itself is never stored)
    key_hint: str = ""                   # last 4 letters of the key, so the admin can tell keys apart
    bus_id: str | None = None            # the bus it is fitted to (None = in the drawer)
    created_at: str = ""
    chip_id: str = ""                    # ESP32 chip ID, when the box joined by itself (see services/device_service.py)
    show_on_map: bool = True             # False: the admin took its bus off every map (the box stays connected)
    kind: str = ESP32                    # ESP32 box or GSM (SIM) tracker
    imei: str | None = None              # GSM trackers: the IMEI they log in with

    # ---- latest report (memory only) ----
    last_seen_ts: float = 0.0            # any report, with or without a position
    last_fix_ts: float = 0.0             # last report with a usable position
    satellites: int | None = None
    hdop: float | None = None            # GPS precision: 1 = excellent, 2-5 = good, above 5 = poor
    battery_v: float | None = None
    rssi_dbm: int | None = None          # Wi-Fi / mobile signal, e.g. -67
    firmware: str = ""
    uptime_s: int | None = None
    reports: int = 0                     # reports since the server started
    last_ip: str = ""
    # ---- GSM trackers only (memory only) ----
    protocol: str = ""                   # "GT06", "H02" ... as detected on its connection
    connected: bool = False              # its mobile-data connection to the tracker port is open
    battery_pct: int | None = None
    gsm_signal: int | None = None        # 0 .. 4
    acc: bool | None = None              # ignition on / off
    charging: bool | None = None         # bus power connected
    relay_cut: bool | None = None        # engine cut relay is on
    alarms: deque = field(default_factory=lambda: deque(maxlen=20))   # (time, alarm name), newest last
    last_reply: str = ""                 # the tracker's answer to the last command
    last_reply_ts: float = 0.0
    last_command: str = ""
    last_command_ts: float = 0.0

    def status(self, now: float | None = None) -> str:
        """NEVER, OFFLINE, NO_FIX or ONLINE (see the constants above)."""
        now = time.time() if now is None else now
        if not self.last_seen_ts:
            return NEVER
        quiet_ok = (rules.TRACKER_OFFLINE_SECONDS if self.kind == GSM and self.connected
                    else rules.DEVICE_OFFLINE_SECONDS)
        if now - self.last_seen_ts > quiet_ok:
            return OFFLINE
        if now - self.last_fix_ts > rules.DEVICE_OFFLINE_SECONDS:
            return NO_FIX
        return ONLINE

    def note_report(self, report: dict, has_fix: bool, ip: str = "") -> None:
        """Remember the health values of a report (position handling is the tracking service's job)."""
        now = time.time()
        self.last_seen_ts = now
        if has_fix:
            self.last_fix_ts = now
        self.satellites = report.get("satellites")
        self.hdop = report.get("hdop")
        self.battery_v = report.get("battery_v")
        self.rssi_dbm = report.get("rssi_dbm")
        self.firmware = report.get("firmware") or self.firmware
        self.uptime_s = report.get("uptime_s")
        self.reports += 1
        self.last_ip = ip

    def note_tracker_health(self, reading) -> None:
        """Battery, signal, ignition, power and alarms from a GSM tracker's reading (services/gsm_protocols.py)."""
        for name in ("battery_pct", "gsm_signal", "acc", "charging"):
            value = getattr(reading, name, None)
            if value is not None:
                setattr(self, name, value)
        if reading.extra.get("relay_cut") is not None:
            self.relay_cut = reading.extra["relay_cut"]
        if reading.satellites is not None:
            self.satellites = reading.satellites
        if reading.alarm:
            self.alarms.append((time.time(), reading.alarm))

    def to_dict(self) -> dict:
        """JSON form for the admin panel (never contains the key or its hash)."""
        return {
            "device_id": self.device_id,
            "kind": self.kind,
            "imei": self.imei,
            "protocol": self.protocol,
            "connected": self.connected,
            "battery_pct": self.battery_pct,
            "gsm_signal": self.gsm_signal,
            "acc": self.acc,
            "charging": self.charging,
            "relay_cut": self.relay_cut,
            "alarms": [{"ts": round(ts, 1), "alarm": name} for ts, name in reversed(self.alarms)],
            "last_reply": self.last_reply,
            "last_reply_ts": round(self.last_reply_ts, 1),
            "last_command": self.last_command,
            "last_command_ts": round(self.last_command_ts, 1),
            "name": self.name,
            "bus_id": self.bus_id,
            "key_hint": self.key_hint,
            "created_at": self.created_at,
            "chip_id": self.chip_id,
            "show_on_map": self.show_on_map,
            "status": self.status(),
            "last_seen_ts": round(self.last_seen_ts, 1),
            "last_seen_iso": _iso(self.last_seen_ts),
            "last_fix_ts": round(self.last_fix_ts, 1),
            "satellites": self.satellites,
            "hdop": self.hdop,
            "battery_v": self.battery_v,
            "rssi_dbm": self.rssi_dbm,
            "firmware": self.firmware,
            "uptime_s": self.uptime_s,
            "reports": self.reports,
            "last_ip": self.last_ip,
        }

    # ---------------------------------------------------------------- database
    @classmethod
    def from_record(cls, record: GpsDeviceRecord) -> "GpsDevice":
        """Build the in-memory device from its database row (no report yet)."""
        return cls(device_id=record.device_id, name=record.name, key_hash=record.key_hash,
                   key_hint=record.key_hint or "", bus_id=record.bus_id, created_at=record.created_at,
                   chip_id=record.chip_id or "", show_on_map=record.show_on_map is not False,
                   kind=record.kind or ESP32, imei=record.imei or None)

    def to_record(self) -> GpsDeviceRecord:
        """Database row for this device's setup (saved with `db.session.merge`)."""
        return GpsDeviceRecord(device_id=self.device_id, name=self.name, bus_id=self.bus_id,
                               key_hash=self.key_hash, key_hint=self.key_hint, created_at=self.created_at,
                               chip_id=self.chip_id or None, show_on_map=self.show_on_map,
                               kind=self.kind, imei=self.imei or None)


def _iso(ts: float) -> str | None:
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else None
