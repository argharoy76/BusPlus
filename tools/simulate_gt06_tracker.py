"""
Pretend to be a SIM-card GPS tracker speaking GT06 - for testing BusPlus without the real box.

It does what a real tracker does after its SMS set-up: connects to the tracker port, logs in
with its IMEI, then sends a position every few seconds (driving along a bus's route), a
heartbeat with battery / signal now and then, and answers commands from the backend.

    1. Start BusPlus:                     python app.py              (tracker port 5023)
    2. In another terminal:               python tools/simulate_gt06_tracker.py
    3. Backend > GPS devices > Add a device > Automatically: approve the tracker (its IMEI is printed).
       Or add it first under Manually as a "SIM GPS tracker" with the same IMEI.
    4. Watch the bus move. Try Control: Locate now, Report every, Reboot ... (answers are printed).
       --sos sends an SOS alarm after 20 seconds.  Ctrl+C stops it.
"""

import argparse
import math
import socket
import struct
import threading
import time
from datetime import UTC, datetime

import requests


def crc_itu(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return ~crc & 0xFFFF


class Tracker:
    def __init__(self, host: str, port: int, imei: str) -> None:
        self.sock = socket.create_connection((host, port), timeout=10)
        self.sock.settimeout(None)
        self.imei = imei
        self.serial = 0
        self.interval = 10.0
        self.lock = threading.Lock()

    def packet(self, protocol: int, content: bytes) -> bytes:
        self.serial = (self.serial + 1) % 0xFFFF
        body = bytes([len(content) + 5, protocol]) + content + struct.pack(">H", self.serial)
        return b"\x78\x78" + body + struct.pack(">H", crc_itu(body)) + b"\r\n"

    def send(self, protocol: int, content: bytes) -> None:
        with self.lock:
            self.sock.sendall(self.packet(protocol, content))

    def login(self) -> None:
        self.send(0x01, bytes.fromhex("0" + self.imei))

    @staticmethod
    def gps_block(lat: float, lng: float, speed: float, course: float) -> bytes:
        now = datetime.now(UTC)
        flags = 0x1000 | (0x0400 if lat >= 0 else 0) | (0x0800 if lng < 0 else 0) | (int(course) & 0x03FF)
        return (bytes([now.year - 2000, now.month, now.day, now.hour, now.minute, now.second, 0xC9])
                + struct.pack(">II", int(abs(lat) * 60 * 30000), int(abs(lng) * 60 * 30000))
                + bytes([min(255, int(speed))]) + struct.pack(">H", flags))

    def position(self, lat: float, lng: float, speed: float, course: float) -> None:
        lbs = bytes.fromhex("01D6") + b"\x01" + bytes.fromhex("1A2B") + bytes.fromhex("00C3D4")   # MCC 470 (BD)
        self.send(0x22, self.gps_block(lat, lng, speed, course) + lbs + b"\x01\x00\x01")

    def heartbeat(self, battery_level: int = 5, signal: int = 4) -> None:
        self.send(0x13, bytes([0x46, battery_level, signal]) + b"\x00\x02")   # ACC on, charging, GPS on

    def alarm(self, lat: float, lng: float, code: int) -> None:
        lbs = b"\x09" + bytes.fromhex("01D6") + b"\x01" + bytes.fromhex("1A2B") + bytes.fromhex("00C3D4")
        self.send(0x16, self.gps_block(lat, lng, 0, 0) + lbs + bytes([0x46, 5, 4, code, 0x02]))

    def reply(self, text: str) -> None:
        data = text.encode()
        self.send(0x15, bytes([4 + len(data)]) + b"\x00\x00\x00\x01" + data + b"\x00\x02")

    def listen(self) -> None:
        """Print the server's answers and answer its commands like a real GT06 tracker."""
        buffer = b""
        while True:
            try:
                chunk = self.sock.recv(1024)
            except OSError:
                return
            if not chunk:
                print("\nThe server closed the connection.")
                return
            buffer += chunk
            while b"\r\n" in buffer and buffer.startswith(b"\x78\x78"):
                length = buffer[2]
                packet, buffer = buffer[:length + 5], buffer[length + 5:]
                if packet[3] == 0x80:
                    command = packet[9:9 + packet[4] - 4].decode(errors="replace")
                    print(f"\nCommand from BusPlus: {command}")
                    if command.startswith("TIMER,"):
                        self.interval = float(command.split(",")[1].rstrip("#"))
                        self.reply(f"TIMER OK! {self.interval:g}s")
                    elif command.startswith("WHERE"):
                        self.reply("Lat:N22.80209,Lon:E89.53398,Course:0.00,Speed:0.00km/h")
                    elif command.startswith("PARAM"):
                        self.reply(f"IMEI:{self.imei};TIMER:{self.interval:g};SERVER:busplus;APN:gpinternet")
                    else:
                        self.reply(f"{command.rstrip('#')} OK!")


def route_points(server: str, step_m: float) -> list[tuple[float, float, float]]:
    routes = requests.get(f"{server}/api/routes", timeout=10).json()["routes"]
    line = [(p["lat"], p["lng"]) for p in routes[0]["polyline_waypoints"]]
    points = []
    for (a_lat, a_lng), (b_lat, b_lng) in zip(line, line[1:], strict=False):
        dist = math.hypot((b_lat - a_lat) * 111320, (b_lng - a_lng) * 111320 * math.cos(math.radians(a_lat)))
        course = (math.degrees(math.atan2((b_lng - a_lng) * math.cos(math.radians(a_lat)), b_lat - a_lat)) + 360) % 360
        steps = max(1, int(dist // step_m))
        for i in range(steps):
            t = i / steps
            points.append((a_lat + (b_lat - a_lat) * t, a_lng + (b_lng - a_lng) * t, course))
    return points


def main() -> None:
    parser = argparse.ArgumentParser(description="Pretend to be a GT06 SIM GPS tracker.")
    parser.add_argument("--host", default="127.0.0.1", help="BusPlus server (default: %(default)s)")
    parser.add_argument("--port", type=int, default=5023, help="tracker port (default: %(default)s)")
    parser.add_argument("--web", default="http://127.0.0.1:5000", help="BusPlus website, for the route line")
    parser.add_argument("--imei", default="868120300123457", help="15-digit IMEI (default: %(default)s)")
    parser.add_argument("--speed", type=float, default=30.0, help="km/h (default: %(default)s)")
    parser.add_argument("--sos", action="store_true", help="send an SOS alarm after 20 seconds")
    args = parser.parse_args()

    tracker = Tracker(args.host, args.port, args.imei)
    tracker.login()
    threading.Thread(target=tracker.listen, daemon=True).start()
    print(f"Connected as IMEI {args.imei}. Approve it in the backend: GPS devices > Add a device > Automatically.")
    started, last_beat = time.time(), 0.0
    sos_sent = False
    try:
        while True:
            points = route_points(args.web, args.speed / 3.6 * tracker.interval)
            for lat, lng, course in points:
                tracker.position(lat, lng, args.speed, course)
                if time.time() - last_beat > 60:
                    tracker.heartbeat()
                    last_beat = time.time()
                if args.sos and not sos_sent and time.time() - started > 20:
                    tracker.alarm(lat, lng, 0x01)
                    sos_sent = True
                    print("\nSOS alarm sent.")
                print(f"  {lat:.6f}, {lng:.6f}  every {tracker.interval:g}s", end="\r")
                time.sleep(tracker.interval)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
