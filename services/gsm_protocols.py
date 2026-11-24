"""
The languages that SIM-card GPS trackers speak over mobile data (GPRS / 4G), so BusPlus can
read them directly. Most cheap trackers - like the Little Spark IoT / Bright Star IT box with
its SOS, ADC, RLY and ACC pins - use one of these two:

  GT06 (binary)  packets start with 0x78 0x78 (or 0x79 0x79 for long ones) and end with 0x0D 0x0A.
                 The tracker logs in with its IMEI, then sends positions, heartbeats and alarms.
                 Every login / heartbeat / alarm must be answered, or the tracker hangs up.
                 Commands to the tracker are plain text inside a 0x80 packet, e.g. "WHERE#".
  H02 (text)     lines like  *HQ,861234567890123,V1,083015,A,2248.1256,N,08932.1456,E,000.00,000,241126,FFFFFBFF#
                 (Sinotrack ST-901 and many others). Commands are text lines too.

Anything else is kept as "unknown" with its first bytes, so the backend can show what arrived
and support for it can be added.

This module only turns bytes into readings and readings into bytes: no sockets, no database.
"""

import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime

GT06 = "GT06"
H02 = "H02"
UNKNOWN = "unknown"

# GT06 alarm codes (status byte 4 of alarm packets) -> what the backend shows
GT06_ALARMS = {
    0x01: "sos", 0x02: "power_cut", 0x03: "vibration", 0x04: "fence_in", 0x05: "fence_out",
    0x06: "overspeed", 0x09: "moved", 0x0E: "low_battery", 0x0F: "low_battery", 0x13: "tamper",
    0x14: "door", 0x19: "low_battery", 0xFE: "acc_on", 0xFF: "acc_off",
}


@dataclass
class Reading:
    """One thing a tracker said, in BusPlus's own units."""
    kind: str                              # "login", "position", "status", "alarm", "reply", "other"
    imei: str | None = None
    has_fix: bool = False
    latitude: float | None = None
    longitude: float | None = None
    speed_kmh: float | None = None
    heading_deg: float | None = None
    satellites: int | None = None
    fix_time: float | None = None          # Unix seconds (UTC), from the tracker's GPS
    acc: bool | None = None                # ignition (ACC wire) on / off
    charging: bool | None = None           # external power connected
    battery_pct: int | None = None
    gsm_signal: int | None = None          # 0 (none) .. 4 (strong)
    alarm: str | None = None               # e.g. "sos", "power_cut", "tamper"
    text: str | None = None                # reply to a command
    extra: dict = field(default_factory=dict)


@dataclass
class Decoded:
    """What came out of a chunk of bytes: readings, answers to send back, and the bytes still incomplete."""
    readings: list[Reading]
    replies: list[bytes]
    rest: bytes


def detect(data: bytes) -> str | None:
    """Which protocol the first bytes of a connection are in (None: not enough bytes yet)."""
    if len(data) < 2:
        return None
    if data[:2] in (b"\x78\x78", b"\x79\x79"):
        return GT06
    if data[:1] == b"*":
        if len(data) < 3:
            return None
        return H02 if data.startswith(b"*HQ") else UNKNOWN
    return UNKNOWN


# =========================================================================
# GT06
# =========================================================================
def crc_itu(data: bytes) -> int:
    """CRC-16/X-25 (called CRC-ITU in the GT06 documents)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return ~crc & 0xFFFF


def gt06_packet(protocol: int, content: bytes, serial: int) -> bytes:
    """A complete short GT06 packet (78 78 ... 0D 0A) around `content`."""
    body = bytes([len(content) + 5, protocol]) + content + struct.pack(">H", serial & 0xFFFF)
    return b"\x78\x78" + body + struct.pack(">H", crc_itu(body)) + b"\r\n"


def gt06_command(text: str, serial: int = 1) -> bytes:
    """A text command for a GT06 tracker, e.g. "WHERE#" or "TIMER,10,300#" (protocol 0x80)."""
    command = text.encode("ascii", "replace")
    content = bytes([4 + len(command)]) + b"\x00\x00\x00\x01" + command
    return gt06_packet(0x80, content, serial)


def _bcd_imei(raw: bytes) -> str:
    """The IMEI from the login packet: 8 bytes of BCD = 16 digits with a leading 0."""
    return raw.hex()[-15:]


def _gt06_gps(body: bytes, start: int) -> tuple[Reading, int]:
    """The GPS block shared by location and alarm packets (18 bytes from `start`)."""
    year, month, day, hour, minute, second = body[start:start + 6]
    info = body[start + 6]
    lat_raw, lng_raw = struct.unpack(">II", body[start + 7:start + 15])
    speed = body[start + 15]
    flags = struct.unpack(">H", body[start + 16:start + 18])[0]
    latitude = lat_raw / 30000.0 / 60.0
    longitude = lng_raw / 30000.0 / 60.0
    if not flags & 0x0400:          # bit 10 clear = south
        latitude = -latitude
    if flags & 0x0800:              # bit 11 set = west
        longitude = -longitude
    try:
        fix_time = datetime(2000 + year, month, day, hour, minute, second, tzinfo=UTC).timestamp()
    except ValueError:
        fix_time = None
    reading = Reading(kind="position", has_fix=bool(flags & 0x1000), latitude=round(latitude, 6),
                      longitude=round(longitude, 6), speed_kmh=float(speed), heading_deg=float(flags & 0x03FF),
                      satellites=info & 0x0F, fix_time=fix_time)
    return reading, start + 18


def _gt06_status(reading: Reading, terminal: int, voltage: int, gsm: int) -> None:
    """Terminal-info byte, voltage level (0-6) and GSM level (0-4) of status and alarm packets."""
    reading.acc = bool(terminal & 0x02)
    reading.charging = bool(terminal & 0x04)
    reading.battery_pct = min(100, round(voltage * 100 / 6)) if voltage <= 6 else None
    reading.gsm_signal = min(gsm, 4)
    reading.extra["relay_cut"] = bool(terminal & 0x80)


def gt06_decode(buffer: bytes) -> Decoded:
    """Split `buffer` into GT06 packets, read each one and work out the answers it needs."""
    readings: list[Reading] = []
    replies: list[bytes] = []
    while True:
        start = min((i for i in (buffer.find(b"\x78\x78"), buffer.find(b"\x79\x79")) if i >= 0), default=-1)
        if start < 0:
            return Decoded(readings, replies, b"")
        buffer = buffer[start:]
        long_packet = buffer[:2] == b"\x79\x79"
        head = 4 if long_packet else 3
        if len(buffer) < head + 1:
            return Decoded(readings, replies, buffer)
        length = struct.unpack(">H", buffer[2:4])[0] if long_packet else buffer[2]
        total = head + length + 2                    # + 0D 0A
        if length < 5 or length > 1024:
            buffer = buffer[2:]                      # not a real packet start: look further
            continue
        if len(buffer) < total:
            return Decoded(readings, replies, buffer)
        packet, buffer = buffer[:total], buffer[total:]
        checked = packet[2:total - 4]
        if packet[-2:] != b"\r\n" or struct.unpack(">H", packet[total - 4:total - 2])[0] != crc_itu(checked):
            continue                                 # damaged on the way: drop it
        protocol = packet[head]
        body = packet[head + 1:total - 6]            # between the protocol number and the serial
        serial = struct.unpack(">H", packet[total - 6:total - 4])[0]
        reading = _gt06_read(protocol, body)
        if reading is not None:
            readings.append(reading)
        if protocol in (0x01, 0x13, 0x16, 0x26, 0x23, 0x27, 0x19, 0x18):
            replies.append(gt06_packet(protocol, b"", serial))   # "got it" (login, heartbeat, alarm)


def _gt06_read(protocol: int, body: bytes) -> Reading | None:
    try:
        if protocol == 0x01 and len(body) >= 8:                          # login
            return Reading(kind="login", imei=_bcd_imei(body[:8]))
        if protocol in (0x12, 0x22, 0x10, 0x11) and len(body) >= 18:     # location
            reading, at = _gt06_gps(body, 0)
            if protocol == 0x22 and len(body) >= at + 9:                  # + LBS (8) + ACC
                reading.acc = bool(body[at + 8])
            return reading
        if protocol in (0x13, 0x23) and len(body) >= 3:                   # heartbeat / status
            reading = Reading(kind="status")
            _gt06_status(reading, body[0], body[1], body[2])
            return reading
        if protocol in (0x16, 0x26, 0x27, 0x19, 0x18) and len(body) >= 18 + 9 + 4:   # alarm
            reading, at = _gt06_gps(body, 0)
            lbs_length = body[at]
            at += max(lbs_length, 9) if lbs_length else 9
            if len(body) >= at + 4:
                _gt06_status(reading, body[at], body[at + 1], body[at + 2])
                code = body[at + 3]
                reading.alarm = GT06_ALARMS.get(code, f"alarm_{code:02x}") if code else None
            reading.kind = "alarm" if reading.alarm else "position"
            return reading
        if protocol in (0x15, 0x21) and len(body) >= 5:                   # reply to a command
            text = body[5:].decode("ascii", "replace")
            return Reading(kind="reply", text="".join(c for c in text if c.isprintable()).strip())
    except (IndexError, struct.error):
        return None
    return Reading(kind="other", extra={"protocol": protocol})


# =========================================================================
# H02
# =========================================================================
H02_LINE = re.compile(rb"\*HQ,[^#]*#")


def _h02_coordinate(value: str, hemisphere: str) -> float | None:
    """ddmm.mmmm / dddmm.mmmm + N/S/E/W -> degrees."""
    try:
        number = float(value)
    except ValueError:
        return None
    degrees = int(number // 100)
    result = degrees + (number - degrees * 100) / 60.0
    return round(-result if hemisphere in ("S", "W") else result, 6)


def h02_decode(buffer: bytes) -> Decoded:
    """Read every complete *HQ,...# line in `buffer` (H02 needs no answers)."""
    readings: list[Reading] = []
    last_end = 0
    for match in H02_LINE.finditer(buffer):
        last_end = match.end()
        parts = match.group().decode("ascii", "replace")[1:-1].split(",")
        if len(parts) < 3:
            continue
        imei, kind = parts[1], parts[2]
        if kind == "V1" and len(parts) >= 12:
            latitude = _h02_coordinate(parts[5], parts[6])
            longitude = _h02_coordinate(parts[7], parts[8])
            try:
                fix_time = datetime.strptime(parts[11] + parts[3], "%d%m%y%H%M%S").replace(tzinfo=UTC).timestamp()
            except ValueError:
                fix_time = None
            try:
                speed = float(parts[9]) * 1.852          # knots -> km/h
                heading = float(parts[10])
            except ValueError:
                speed = heading = None
            reading = Reading(kind="position", imei=imei, has_fix=parts[4] == "A", latitude=latitude,
                              longitude=longitude, speed_kmh=speed, heading_deg=heading, fix_time=fix_time)
            if len(parts) >= 13 and re.fullmatch(r"[0-9A-Fa-f]{8}", parts[12]):
                status = int(parts[12], 16)
                reading.acc = not status & 0x400          # bit low = active
                if not status & 0x02:
                    reading.kind, reading.alarm = "alarm", "sos"
            readings.append(reading)
        else:
            readings.append(Reading(kind="reply" if kind.startswith("V4") else "status", imei=imei,
                                    text=",".join(parts[2:])))
    rest = buffer[last_end:]
    if len(rest) > 2048:
        rest = rest[-512:]
    return Decoded(readings, [], rest)


def h02_command(imei: str, name: str, *values: str) -> bytes:
    """An H02 command line, e.g. *HQ,<imei>,D1,083015,30,1#"""
    now = datetime.now(UTC).strftime("%H%M%S")
    return ("*HQ," + ",".join([imei, name, now, *values]) + "#").encode("ascii", "replace")


# =========================================================================
# Commands the backend can send, per protocol
# =========================================================================
def command_bytes(protocol: str, imei: str, action: str, value: str = "", serial: int = 1,
                  texts: dict | None = None) -> bytes | None:
    """
    The bytes for a backend action ("locate", "interval", "reboot", "cut", "restore", "custom"),
    or None when this protocol can't do it. `texts` are the GT06 command texts from content/rules.py.
    """
    texts = texts or {}
    if protocol == GT06:
        if action == "custom":
            return gt06_command(value, serial)
        if action == "interval":
            return gt06_command(texts.get("interval", "TIMER,{seconds},{seconds}#").format(seconds=value), serial)
        template = texts.get(action)
        return gt06_command(template, serial) if template else None
    if protocol == H02:
        if action == "custom":
            return value.encode("ascii", "replace")
        if action == "interval":
            return h02_command(imei, "D1", str(value), "1")
        if action == "cut":
            return h02_command(imei, "S20", "1", "1")
        if action == "restore":
            return h02_command(imei, "S20", "0", "0")
        if action == "reboot":
            return h02_command(imei, "R1")
        return None
    return None
