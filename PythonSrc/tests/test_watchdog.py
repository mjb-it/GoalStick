import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

from StickCheck import watchdog as watchdog_module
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


class TestNotifySocketStaysPrivate:
    """
    bluetoothctl sends STOPPING=1 to $NOTIFY_SOCKET when it exits. Run from
    the service with that variable inherited, it told systemd the service
    was stopping, and systemd killed the service 20 seconds later - every
    time the Bluetooth listener started.
    """

    @pytest.fixture
    def systemd(self, monkeypatch):
        seen = []

        class Notifier:
            def __init__(self):
                self.address = os.environ.get("NOTIFY_SOCKET")
                seen.append(self)

            def notify(self, state):
                pass

        monkeypatch.setattr(watchdog_module, "sdnotify", types.SimpleNamespace(SystemdNotifier=Notifier))
        monkeypatch.setattr(watchdog_module, "WATCHDOG_AVAILABLE", True)
        monkeypatch.setattr(watchdog_module, "_notifier", None, raising=False)
        monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
        return seen

    def test_commands_the_service_runs_cannot_reach_the_socket(self, systemd):
        SystemdWatchdog()

        child = subprocess.run(
            [sys.executable, "-c", "import os; print(os.environ.get('NOTIFY_SOCKET'))"],
            capture_output=True, text=True,
        )

        assert child.stdout.strip() == "None"

    def test_the_service_itself_still_reaches_systemd(self, systemd):
        wd = SystemdWatchdog()

        assert wd._notifier.address == "/run/systemd/notify"

    def test_a_second_watchdog_in_the_process_still_reaches_systemd(self, systemd):
        SystemdWatchdog()
        second = SystemdWatchdog()

        assert second._notifier is not None
        assert second._notifier.address == "/run/systemd/notify"

    def test_unit_only_listens_to_the_service_process(self):
        unit = (Path(watchdog_module.__file__).parent.parent / "goalstick.service").read_text()
        settings = [line.strip() for line in unit.splitlines() if line.strip().startswith("NotifyAccess")]

        assert settings == ["NotifyAccess=main"]
