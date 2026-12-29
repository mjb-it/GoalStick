"""
systemd watchdog support.

The service unit sets WatchdogSec=60, so systemd kills and restarts the
process if it does not send WATCHDOG=1 at least that often. This helper owns
a background thread that pings every `interval` seconds for the whole life of
the process, regardless of which mode (normal, no-WiFi wait, pairing) the
main thread is in. Given a health check, it pings only while that check
passes, so a main loop that has hung is restarted too.
"""

import logging
import os
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

try:
    import sdnotify
    WATCHDOG_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on environment
    sdnotify = None
    WATCHDOG_AVAILABLE = False
    log.debug("sdnotify not available - watchdog disabled")


# One notifier for the whole process: see _open_notifier.
_notifier = None
_notifier_lock = threading.Lock()


def _open_notifier():
    """
    The process's connection to systemd, or None when there is none.

    Opening it takes NOTIFY_SOCKET out of the environment, so the commands
    the service runs do not inherit it. bluetoothctl (like any tool built on
    BlueZ's main loop) sends STOPPING=1 to that socket when it exits; with
    the variable inherited, every bluetoothctl call told systemd the service
    was stopping, and systemd killed the service TimeoutStopSec later.
    """
    global _notifier
    if not WATCHDOG_AVAILABLE:
        return None
    with _notifier_lock:
        if _notifier is None:
            _notifier = sdnotify.SystemdNotifier()
            os.environ.pop("NOTIFY_SOCKET", None)
        return _notifier


class SystemdWatchdog:
    def __init__(self, interval: float = 20.0, health_check: Optional[Callable[[], bool]] = None):
        self.interval = interval
        # While this returns False the watchdog is not fed, so systemd
        # restarts the service once WatchdogSec runs out. Without it the
        # ping only proves that this thread is alive.
        self._health_check = health_check
        self._reported_unhealthy = False
        self._notifier = _open_notifier()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._started = False

    def _notify(self, state: str) -> None:
        if not self._notifier:
            return
        try:
            self._notifier.notify(state)
        except Exception as e:  # never let a notify failure take the service down
            log.debug(f"sd_notify failed: {e}")

    def set_health_check(self, health_check: Optional[Callable[[], bool]]) -> None:
        self._health_check = health_check

    def _is_healthy(self) -> bool:
        check = self._health_check
        if check is None:
            return True
        try:
            return bool(check())
        except Exception as e:  # a bug in the check must not restart the service
            log.warning(f"Watchdog health check failed to run: {e}")
            return True

    def _tick(self) -> None:
        if self._is_healthy():
            self._reported_unhealthy = False
            self._notify("WATCHDOG=1")
        elif not self._reported_unhealthy:
            self._reported_unhealthy = True
            log.error("Service is not making progress - withholding the watchdog ping so systemd restarts it")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._tick()
            self._stop_event.wait(self.interval)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        self._notify("READY=1")
        self._thread = threading.Thread(target=self._loop, daemon=True, name="SystemdWatchdog")
        self._thread.start()
        if self._notifier:
            log.info(f"Systemd watchdog started (ping every {self.interval:.0f}s)")

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._notify("STOPPING=1")
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def set_status(self, text: str) -> None:
        """Publish a short status line visible in `systemctl status`."""
        self._notify(f"STATUS={text}")

    def is_running(self) -> bool:
        return self._started
