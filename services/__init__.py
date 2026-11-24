"""
BusPlus services: the app's logic, shared by all controllers.

There is exactly one instance of each service per server process. `create_app()`
calls `load()` on them to fill them from the database.

Note: because live bus data is kept in memory, run the app as ONE process
(gunicorn.conf.py does this). Many open maps are still fine - gevent handles them.
"""

from services.device_service import DeviceService
from services.tracking_service import TrackingService

tracking = TrackingService()
devices = DeviceService()

from services.tracker_server import TrackerServer  # noqa: E402  (needs `tracking` and `devices` above)

trackers = TrackerServer()        # the tracker port for SIM-card GPS trackers

__all__ = ["devices", "trackers", "tracking"]
