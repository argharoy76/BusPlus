"""
SIM-card GPS trackers (GT06 / H02) on the tracker port: decoding, joining by IMEI, positions
moving the bus, health and alarms, and commands from the backend.
"""

import socket
import struct
import time

import pytest

from models.device import GSM, NO_FIX, OFFLINE, GpsDevice
from services import devices, gsm_protocols, trackers
from services.gsm_protocols import crc_itu, gt06_decode, gt06_packet, h02_decode

IMEI = "868120300123457"


def gps_block(lat, lng, speed=30, course=90, valid=True):
    now = time.gmtime()
    flags = (0x1000 if valid else 0) | (0x0400 if lat >= 0 else 0) | (int(course) & 0x3FF)
    return (bytes([now.tm_year - 2000, now.tm_mon, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec, 0xC8])
            + struct.pack(">II", int(lat * 60 * 30000), int(lng * 60 * 30000)) + bytes([speed])
            + struct.pack(">H", flags))


def login_packet(imei=IMEI):
    return gt06_packet(0x01, bytes.fromhex("0" + imei), 1)


def position_packet(lat, lng, speed=30):
    return gt06_packet(0x22, gps_block(lat, lng, speed) + bytes(8) + b"\x01\x00\x01", 2)


def alarm_packet(lat, lng, code):
    return gt06_packet(0x16, gps_block(lat, lng, 0) + b"\x09" + bytes(8) + bytes([0x46, 4, 3, code, 2]), 3)


def heartbeat_packet(voltage=3, gsm=2):
    return gt06_packet(0x13, bytes([0x06, voltage, gsm]) + b"\x00\x02", 4)


def wait_for(check, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def port(app):
    """A tracker port on a free local port for this test."""
    trackers.stop()
    assert trackers.start("127.0.0.1", 0)
    yield trackers.port
    trackers.stop()


def connect(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    return sock


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------
def test_gt06_login_reply_matches_the_protocol_document():
    login = bytes.fromhex("78780D01012345678901234500018CDD0D0A")         # example from the GT06 document
    decoded = gt06_decode(login)
    assert decoded.readings[0].imei == "123456789012345"
    assert decoded.replies == [bytes.fromhex("78780501 0001D9DC0D0A".replace(" ", ""))]


def test_gt06_position_values_and_split_packets():
    packet = bytearray(bytes.fromhex("78781F120B081D112E10CC027AC7EB0C46584900148F01CC00287D001FB8000380810D0A"))
    packet[-4:-2] = struct.pack(">H", crc_itu(bytes(packet[2:-4])))
    first = gt06_decode(bytes(packet[:12]))
    assert first.readings == [] and first.rest == bytes(packet[:12])
    reading = gt06_decode(first.rest + bytes(packet[12:])).readings[0]
    values = (reading.latitude, reading.longitude, reading.heading_deg, reading.has_fix)
    assert values == (23.111668, 114.409285, 143.0, True)


def test_gt06_status_alarm_reply_and_damaged_packets():
    status = gt06_decode(heartbeat_packet(voltage=6, gsm=4)).readings[0]
    assert status.battery_pct == 100 and status.gsm_signal == 4 and status.acc and status.charging
    alarm = gt06_decode(alarm_packet(22.8, 89.55, 0x01)).readings[0]
    assert alarm.kind == "alarm" and alarm.alarm == "sos"
    reply = gt06_decode(gt06_packet(0x15, b"\x0c\x00\x00\x00\x01TIMER OK!\x00\x02", 5)).readings[0]
    assert reply.kind == "reply" and reply.text.startswith("TIMER OK!")
    broken = bytearray(heartbeat_packet())
    broken[-3] ^= 0xFF
    assert gt06_decode(bytes(broken)).readings == []


def test_h02_lines():
    data = b"*HQ,861234567890123,V1,083015,A,2248.1256,N,08932.1456,E,010.00,180,241126,FFFFFBFF#*HQ,86"
    decoded = h02_decode(data)
    reading = decoded.readings[0]
    assert reading.imei == "861234567890123" and reading.has_fix
    assert abs(reading.latitude - 22.802093) < 1e-5 and abs(reading.speed_kmh - 18.52) < 0.01
    assert decoded.rest == b"*HQ,86"
    assert gsm_protocols.detect(b"\x78\x78") == gsm_protocols.GT06
    assert gsm_protocols.detect(b"*HQ,1") == gsm_protocols.H02
    assert gsm_protocols.detect(b"\x7e\x01\x00") == gsm_protocols.UNKNOWN


# ---------------------------------------------------------------------------
# The tracker port
# ---------------------------------------------------------------------------
def test_unknown_tracker_asks_to_join_and_moves_its_bus_after_approval(admin, client, port):
    sock = connect(port)
    sock.sendall(login_packet())
    assert sock.recv(64)[:4] == b"\x78\x78\x05\x01"                 # login answered
    assert wait_for(lambda: any(w["chip_id"] == IMEI for w in devices.waiting_boxes()))
    waiting = admin.get("/api/admin/devices").get_json()["waiting"]
    assert waiting[0]["kind"] == "gsm" and waiting[0]["protocol"] == "GT06"

    # before approval its positions move nothing
    sock.sendall(position_packet(22.7725, 89.5855))
    time.sleep(0.2)
    assert not client.get("/api/buses").get_json()["buses"][0]["is_active"]

    reply = admin.post(f"/api/admin/devices/waiting/{IMEI}/approve", json={"bus_id": "KU-BUS-01"}).get_json()
    assert reply["success"] and reply["device"]["kind"] == "gsm" and reply["device"]["imei"] == IMEI

    for lat in (22.7725, 22.7735, 22.7745):
        sock.sendall(position_packet(lat, 89.5855))
        time.sleep(0.05)
    sock.sendall(heartbeat_packet(voltage=3, gsm=2))
    assert wait_for(lambda: {b["bus_id"]: b for b in client.get("/api/buses").get_json()["buses"]}
                    ["KU-BUS-01"]["is_active"])
    device = devices.by_imei(IMEI)
    assert wait_for(lambda: device.battery_pct == 50)
    assert device.connected and device.protocol == "GT06" and device.gsm_signal == 2
    sock.close()
    assert wait_for(lambda: not device.connected)


def test_tracker_added_by_hand_alarms_and_commands(admin, port):
    resp = admin.post("/api/admin/devices", json={"name": "SIM box", "bus_id": "KU-BUS-02", "kind": "gsm",
                                                    "imei": IMEI}).get_json()
    assert resp["success"] and "port" in resp["tracker"] and "settings" not in resp
    device_id = resp["device"]["device_id"]
    assert admin.post("/api/admin/devices", json={"name": "Again", "kind": "gsm", "imei": IMEI}).status_code == 400
    assert admin.post("/api/admin/devices", json={"name": "Bad", "kind": "gsm", "imei": "12345"}).status_code == 400

    # not connected yet: commands are refused
    assert admin.post(f"/api/admin/devices/{device_id}/command", json={"action": "locate"}).status_code == 409

    sock = connect(port)
    sock.sendall(login_packet())
    sock.recv(64)
    sock.sendall(alarm_packet(22.80, 89.55, 0x01))
    assert sock.recv(64)[3] == 0x16                                  # alarm answered
    device = devices.by_imei(IMEI)
    assert wait_for(lambda: device.alarms and device.alarms[-1][1] == "sos")

    reply = admin.post(f"/api/admin/devices/{device_id}/command", json={"action": "interval", "value": "10"})
    assert reply.status_code == 200
    packet = sock.recv(64)
    assert packet[3] == 0x80 and b"TIMER,10,10#" in packet

    assert admin.post(f"/api/admin/devices/{device_id}/command",
                      json={"action": "interval", "value": "1"}).status_code == 400
    assert admin.post(f"/api/admin/devices/{device_id}/command", json={"action": "cut"}).status_code == 400
    assert admin.post(f"/api/admin/devices/{device_id}/command",
                      json={"action": "cut", "confirm": "CUT"}).status_code == 200
    assert b"RELAY,1#" in sock.recv(64)
    assert admin.post(f"/api/admin/devices/{device_id}/command",
                      json={"action": "custom", "value": "PARAM#"}).status_code == 200
    assert b"PARAM#" in sock.recv(64)

    sock.sendall(gt06_packet(0x15, b"\x0f\x00\x00\x00\x01IMEI:8681;TIMER:10\x00\x02", 9))
    assert wait_for(lambda: device.last_reply.startswith("IMEI:8681"))
    listed = admin.get("/api/admin/devices").get_json()["devices"][0]
    assert listed["alarms"][0]["alarm"] == "sos" and listed["last_command"] == "PARAM#"
    sock.close()


def test_engine_cut_is_refused_while_the_bus_moves(admin, port, services):
    tracking, _ = services
    resp = admin.post("/api/admin/devices", json={"name": "SIM box", "bus_id": "KU-BUS-01", "kind": "gsm",
                                                    "imei": IMEI}).get_json()
    sock = connect(port)
    sock.sendall(login_packet())
    sock.recv(64)
    assert wait_for(lambda: trackers.is_connected(IMEI))
    tracking.start_trip("KU-BUS-01")
    tracking.get_bus("KU-BUS-01").speed_kmh = 35.0
    reply = admin.post(f"/api/admin/devices/{resp['device']['device_id']}/command",
                       json={"action": "cut", "confirm": "CUT"})
    assert reply.status_code == 400 and "moving" in reply.get_json()["message"]
    sock.close()


def test_rejected_tracker_is_disconnected_and_unknown_protocols_are_kept(admin, port):
    sock = connect(port)
    sock.sendall(login_packet())
    sock.recv(64)
    assert wait_for(lambda: devices.waiting_boxes())
    assert admin.post(f"/api/admin/devices/waiting/{IMEI}/reject").status_code == 200
    sock.sendall(heartbeat_packet())
    sock.recv(64)                                                    # the heartbeat answer ...
    assert wait_for(lambda: sock.recv(64) == b"")                    # ... then the server hangs up
    sock.close()

    other = connect(port)
    other.sendall(b"\x7e\x01\x00\x00\x2d\x01\x23\x45\x67\x89\x01")  # JT808, not supported yet
    assert wait_for(lambda: trackers.unknown_connections())
    assert admin.get("/api/admin/devices").get_json()["unknown_trackers"][0]["data"].startswith("7e 01")
    other.close()


def test_connected_tracker_is_not_offline_between_heartbeats():
    device = GpsDevice(device_id="GPS-01", name="T", key_hash="x", kind=GSM, connected=True, last_seen_ts=1000.0)
    assert device.status(1000 + 200) == NO_FIX              # heartbeat every 3 minutes
    assert device.status(1000 + 500) == OFFLINE
    device.connected = False                                # hung up: offline after a minute, as before
    assert device.status(1000 + 70) == OFFLINE
