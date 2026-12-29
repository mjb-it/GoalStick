import sys
from unittest.mock import MagicMock

sys.modules['nhlpy'] = MagicMock()

from StickCheck.watchdog import SystemdWatchdog


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def notify(self, state):
        self.sent.append(state)


def make(health_check=None):
    wd = SystemdWatchdog(interval=0.01, health_check=health_check)
    wd._notifier = FakeNotifier()
    return wd


class TestHealthGatedPing:
    def test_pings_without_a_health_check(self):
        wd = make()
        wd._tick()
        assert wd._notifier.sent == ["WATCHDOG=1"]

    def test_pings_while_healthy(self):
        wd = make(lambda: True)
        wd._tick()
        assert wd._notifier.sent == ["WATCHDOG=1"]

    def test_withholds_ping_when_unhealthy(self):
        # No ping -> systemd's WatchdogSec expires -> the service is restarted.
        wd = make(lambda: False)
        wd._tick()
        assert wd._notifier.sent == []

    def test_broken_health_check_does_not_kill_the_service(self):
        def check():
            raise RuntimeError("bug")
        wd = make(check)
        wd._tick()
        assert wd._notifier.sent == ["WATCHDOG=1"]

    def test_health_check_can_be_set_later(self):
        wd = make()
        wd.set_health_check(lambda: False)
        wd._tick()
        assert wd._notifier.sent == []
