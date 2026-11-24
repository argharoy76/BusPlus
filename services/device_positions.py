"""
What a position from any GPS device does to its bus - shared by the ESP32 boxes (HTTP,
controllers/device_controller.py) and the SIM trackers (TCP, services/tracker_server.py).
"""

import time

from content import rules
from models.device import GpsDevice
from services import tracking

NO_BUS = "no_bus"          # the device isn't fitted to a bus
OFF_MAP = "off_map"        # the admin took its bus off the map
MOVED = "moved"            # the bus was moved (or is live and waiting for a fix)


def usable_fix_time(fix_time: float | None, age_s: float | None) -> float | None:
    """The fix's time on a sane clock: the GPS time, or now minus its age if the GPS time looks wrong."""
    now = time.time()
    if fix_time is None or abs(now - fix_time) > 300:
        return now - age_s if age_s is not None else None
    return fix_time


def apply_position(device: GpsDevice, has_fix: bool, latitude: float | None, longitude: float | None,
                   speed_kmh: float | None = None, heading_deg: float | None = None,
                   accuracy_m: float | None = None, fix_time: float | None = None) -> str:
    """
    Move the device's bus on every map (or only note that the device is there). Returns NO_BUS,
    OFF_MAP or MOVED. A fix older than DEVICE_MAX_FIX_AGE_SECONDS is not shown live.
    """
    bus = tracking.get_bus(device.bus_id)
    if bus is None:
        return NO_BUS
    if not device.show_on_map:                    # the admin took this bus off the map: note the report only
        if bus.is_active and not bus.is_simulating:
            tracking.stop_trip(bus.bus_id)
        return OFF_MAP
    too_old = fix_time is not None and time.time() - fix_time > rules.DEVICE_MAX_FIX_AGE_SECONDS
    if has_fix and not too_old and latitude is not None and longitude is not None:
        if bus.is_simulating:                     # real GPS wins over an admin test drive
            tracking.stop_trip(bus.bus_id)
        if not bus.is_active:
            tracking.start_trip(bus.bus_id)
        tracking.update_location(bus.bus_id, latitude, longitude, speed_kmh=speed_kmh, heading_deg=heading_deg,
                                 accuracy_m=accuracy_m, fix_time=fix_time)
    return MOVED
