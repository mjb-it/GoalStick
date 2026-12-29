"""
Process-wide "long maintenance operation in progress" flag.

Updates (apt, pip, flashing the ESP32) can take many minutes. While one runs:

* the network watchdog must not reboot the Pi halfway through dpkg, and
* the scheduler is expected to be silent, so the systemd watchdog must not
  treat that silence as a hang.
"""

import logging
import threading
from contextlib import contextmanager

log = logging.getLogger(__name__)

_lock = threading.Lock()
_active = []


@contextmanager
def in_maintenance(reason: str):
    with _lock:
        _active.append(reason)
    try:
        yield
    finally:
        with _lock:
            _active.remove(reason)


def in_progress() -> bool:
    with _lock:
        return bool(_active)


def current() -> str:
    """What is running, for log messages ("" when nothing is)."""
    with _lock:
        return ", ".join(_active)
