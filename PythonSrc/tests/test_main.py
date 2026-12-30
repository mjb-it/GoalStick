import sys
import threading
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

import main
from StickCheck import SchedulerConfig


@pytest.fixture
def service(monkeypatch):
    svc = main.Service(SchedulerConfig())
    svc.clock = 1000.0
    monkeypatch.setattr(svc, "_now", lambda: svc.clock)
    svc.service_start_time = svc.clock
    return svc


@pytest.fixture
def resets(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "factory_reset", lambda led_controller=None: calls.append(1) or True)
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **k: MagicMock(returncode=0))
    return calls


class FakeLights:
    """Stands in for the status LED and records the timers the service starts."""

    def __init__(self):
        self.state = main.DeviceState.OFF
        self.timers = []

    def set_state(self, state):
        self.state = state

    def get_state(self):
        return self.state


@pytest.fixture
def lights(service, monkeypatch):
    fake = FakeLights()
    service.status_led = fake

    class Timer:
        def __init__(self, seconds, function):
            fake.timers.append((seconds, function))
            self.daemon = False

        def start(self):
            pass

    monkeypatch.setattr(main.threading, "Timer", Timer)
    return fake


class TestFactoryReset:
    def test_blocked_shortly_after_start(self, service, resets):
        service.clock += 5
        service._on_factory_reset()
        service._on_factory_reset()
        assert resets == []

    def test_first_long_hold_only_arms(self, service, resets):
        service.clock += 120
        service._on_factory_reset()
        assert resets == []

    def test_second_long_hold_soon_after_resets(self, service, resets):
        service.clock += 120
        service._on_factory_reset()
        service.clock += 20
        service._on_factory_reset()
        assert resets == [1]

    def test_arming_expires(self, service, resets):
        # A bumped button in October must not leave the stick one long
        # press away from a wipe in March.
        service.clock += 120
        service._on_factory_reset()
        service.clock += main.FACTORY_RESET_ARM_SECONDS + 1
        service._on_factory_reset()
        assert resets == []
        service.clock += 20
        service._on_factory_reset()
        assert resets == [1]

    def test_armed_reset_shows_on_the_lights(self, service, resets, lights):
        # Without a signal there is no telling a stick that is waiting for
        # the second hold from one that ignored the first.
        service.clock += 120
        service._on_factory_reset()
        assert lights.state == main.DeviceState.RESET_ARMED

    def test_lights_go_back_when_the_arming_lapses(self, service, resets, lights):
        lights.state = main.DeviceState.NO_NETWORK
        service.clock += 120
        service._on_factory_reset()
        seconds, lapse = lights.timers[-1]
        assert seconds == main.FACTORY_RESET_ARM_SECONDS

        service.clock += seconds + 1
        lapse()

        assert lights.state == main.DeviceState.NO_NETWORK
        assert resets == []

    def test_an_old_timer_does_not_cancel_a_newer_arming(self, service, resets, lights):
        service.clock += 120
        service._on_factory_reset()
        _, first_lapse = lights.timers[-1]
        service.clock += main.FACTORY_RESET_ARM_SECONDS + 1
        service._on_factory_reset()          # armed again, later

        service.clock += 5
        first_lapse()                        # the first arming's timer fires late

        assert lights.state == main.DeviceState.RESET_ARMED

    def test_network_coming_back_while_armed_is_not_forgotten(self, service, resets, lights):
        # The light was blinking red for "no network" when the button was
        # held. The network returns during the minute: afterwards the light
        # must not go back to blinking red.
        lights.state = main.DeviceState.NO_NETWORK
        service.clock += 120
        service._on_factory_reset()
        _, lapse = lights.timers[-1]

        service._on_connectivity(True)
        assert lights.state == main.DeviceState.RESET_ARMED

        service.clock += main.FACTORY_RESET_ARM_SECONDS + 1
        lapse()
        assert lights.state == main.DeviceState.OFF

    def test_network_dropping_while_armed_shows_afterwards(self, service, resets, lights):
        service.clock += 120
        service._on_factory_reset()
        _, lapse = lights.timers[-1]

        service._on_connectivity(False)
        assert lights.state == main.DeviceState.RESET_ARMED

        service.clock += main.FACTORY_RESET_ARM_SECONDS + 1
        lapse()
        assert lights.state == main.DeviceState.NO_NETWORK

    def test_uptime_guard_ignores_wall_clock_steps(self, monkeypatch, resets):
        # No RTC: the wall clock jumps forward by months when NTP syncs,
        # which must not look like 60 s of uptime.
        monkeypatch.setattr(main.time, "time", lambda: 2_000_000_000.0)
        svc = main.Service(SchedulerConfig())
        svc._on_factory_reset()
        svc._on_factory_reset()
        assert resets == []


class TestWaitForWifiSetup:
    def make(self, monkeypatch, service, configured=True):
        restarts = []
        monkeypatch.setattr(main.subprocess, "run", lambda cmd, **k: restarts.append(cmd) or MagicMock(returncode=0))
        monkeypatch.setattr(main, "is_wifi_configured", lambda: configured)
        service.status_led = MagicMock()
        service.bt_command_server = MagicMock()
        service.bt_command_server.is_busy.return_value = False
        return restarts

    def waiting(self, service):
        thread = threading.Thread(target=service.wait_for_wifi_setup, kwargs={"poll_seconds": 0.01}, daemon=True)
        thread.start()
        thread.join(timeout=0.2)
        return thread

    def test_carries_on_once_wifi_is_configured(self, monkeypatch, service):
        # No service restart: that would cut off the app that just sent the
        # network, and it is the same process that goes on to follow games.
        restarts = self.make(monkeypatch, service)
        assert service.wait_for_wifi_setup(poll_seconds=0.01) is True
        assert restarts == []
        service.status_led.set_state.assert_called_with(main.DeviceState.OFF)

    def test_keeps_waiting_while_the_stick_is_still_joining_the_network(self, monkeypatch, service):
        # The profile exists from the moment the join is attempted; if the
        # password turns out to be wrong it is removed again.
        self.make(monkeypatch, service)
        service.bt_command_server.is_busy.return_value = True
        thread = self.waiting(service)
        assert thread.is_alive()
        service.bt_command_server.is_busy.return_value = False
        thread.join(timeout=2)
        assert not thread.is_alive()

    def test_gives_up_when_the_service_is_stopping(self, monkeypatch, service):
        self.make(monkeypatch, service, configured=False)
        thread = self.waiting(service)
        assert thread.is_alive()
        service._stop_event.set()
        thread.join(timeout=2)
        assert not thread.is_alive()

    def test_reports_whether_wifi_arrived(self, monkeypatch, service):
        self.make(monkeypatch, service, configured=False)
        service._stop_event.set()
        assert service.wait_for_wifi_setup(poll_seconds=0.01) is False


class TestStartupGuard:
    def test_rollback_restarts_the_interpreter_on_the_old_code(self):
        execs = []
        main.guard_startup(check=lambda: "rolled_back", execv=lambda exe, argv: execs.append((exe, argv)))
        assert execs == [(sys.executable, [sys.executable] + sys.argv)]

    @pytest.mark.parametrize("outcome", ["none", "counting", "rollback_failed"])
    def test_otherwise_start_normally(self, outcome):
        execs = []
        main.guard_startup(check=lambda: outcome, execv=lambda exe, argv: execs.append(1))
        assert execs == []

    def test_a_broken_guard_never_blocks_startup(self):
        def check():
            raise RuntimeError("state file unreadable")
        main.guard_startup(check=check, execv=lambda exe, argv: pytest.fail("must not exec"))


class TestUpdateConfirmation:
    def test_update_is_confirmed_after_staying_up(self, monkeypatch, service):
        confirmed = threading.Event()
        monkeypatch.setattr(main, "mark_update_healthy", confirmed.set)
        service.confirm_update_after(0.01)
        assert confirmed.wait(2)

    def test_not_confirmed_if_the_service_stops_first(self, monkeypatch, service):
        confirmed = threading.Event()
        monkeypatch.setattr(main, "mark_update_healthy", confirmed.set)
        service.confirm_update_after(0.2)
        service.shutdown()
        assert not confirmed.wait(0.5)


class TestHealth:
    def test_healthy_before_the_scheduler_exists(self, service):
        assert service.is_healthy() is True

    def test_follows_the_scheduler(self, service):
        service.scheduler = MagicMock()
        service.scheduler.is_healthy.return_value = False
        assert service.is_healthy() is False

    def test_watchdog_is_given_the_health_check(self, service):
        notifier = MagicMock()
        service.systemd_watchdog._notifier = notifier
        service.scheduler = MagicMock()
        service.scheduler.is_healthy.return_value = False
        service.systemd_watchdog._tick()
        notifier.notify.assert_not_called()


class TestConfig:
    def test_live_polling_is_gentle_on_the_nhl_api(self):
        # 0.5 s polling is 2 requests a second for three hours, each on a
        # fresh TLS connection; goals do not need that.
        assert main.build_config().check_interval >= 2.0


class TestRun:
    def test_install_fixups_are_applied_at_start(self, monkeypatch, service):
        # A device that auto-updated to this version was updated by the
        # previous version's code, which knows nothing about new unit
        # lines or the Bluetooth drop-in. They are applied on the next start.
        order = []
        monkeypatch.setattr(main, "apply_install_fixups", lambda: order.append("fixups"))
        monkeypatch.setattr(main, "StickCheckScheduler", lambda config: MagicMock())
        monkeypatch.setattr(main, "StatusLED", lambda: MagicMock())
        monkeypatch.setattr(main, "is_wifi_configured", lambda: True)
        monkeypatch.setattr(main, "BluetoothCommandServer",
                            lambda **k: order.append("bluetooth") or MagicMock())
        monkeypatch.setattr(main, "NetworkWatchdog", lambda **k: MagicMock())
        monkeypatch.setattr(service, "setup_button_handler", lambda: None)
        monkeypatch.setattr(service.systemd_watchdog, "start", lambda: None)
        monkeypatch.setattr(main.time, "sleep", lambda s: None)
        service.run()
        assert order == ["fixups", "bluetooth"]


class TestRunWithoutWifi:
    """A stick that has never been set up must still be reachable from the app."""

    @pytest.fixture
    def started(self, monkeypatch, service):
        order = []
        scheduler = MagicMock()
        scheduler.start.side_effect = lambda: order.append("scheduler")
        monkeypatch.setattr(main, "apply_install_fixups", lambda: None)
        monkeypatch.setattr(main, "StickCheckScheduler", lambda config: scheduler)
        monkeypatch.setattr(main, "StatusLED", lambda: MagicMock())
        monkeypatch.setattr(main, "BluetoothCommandServer",
                            lambda **k: order.append("bluetooth") or MagicMock())
        monkeypatch.setattr(main, "NetworkWatchdog", lambda **k: MagicMock())
        monkeypatch.setattr(service, "setup_button_handler", lambda: order.append("button"))
        monkeypatch.setattr(service.systemd_watchdog, "start", lambda: None)
        monkeypatch.setattr(main.time, "sleep", lambda s: None)
        monkeypatch.setattr(main, "is_wifi_configured", lambda: False)
        return order

    def test_bluetooth_listens_before_wifi_is_set_up(self, monkeypatch, service, started):
        def wait(poll_seconds=5):
            started.append("waiting")
            return False
        monkeypatch.setattr(service, "wait_for_wifi_setup", wait)
        service.run()
        assert started == ["button", "bluetooth", "waiting"]

    def test_goes_on_to_follow_games_once_wifi_arrives(self, monkeypatch, service, started):
        monkeypatch.setattr(service, "wait_for_wifi_setup", lambda poll_seconds=5: True)
        service.run()
        assert started == ["button", "bluetooth", "scheduler"]

    def test_the_configured_name_reaches_the_listener(self, monkeypatch, service, started):
        seen = {}
        monkeypatch.setattr(main, "BluetoothCommandServer", lambda **k: seen.update(k) or MagicMock())
        monkeypatch.setattr(service, "wait_for_wifi_setup", lambda poll_seconds=5: False)
        service.config.bluetooth_device_name = "bench"
        service.run()
        assert seen["device_name"] == "bench"
