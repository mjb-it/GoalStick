import sys
import time
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

import StickCheck.status_led as sl
from StickCheck.status_led import DeviceState, StatusLED


class FakeStrip:
    """Records what the status LED asks the strip to do, with timestamps."""

    def __init__(self, solid=True):
        self.solid = solid
        self.events = []

    def supports_solid(self):
        return self.solid

    def show_color(self, hex_color):
        self.events.append((time.monotonic(), hex_color))
        return True

    def idle(self):
        self.events.append((time.monotonic(), "idle"))
        return True

    def colours(self):
        return [c for _, c in self.events]


@pytest.fixture
def run_led():
    leds = []

    def start(strip, state):
        led = StatusLED(led_controller=strip)
        led.start()
        led.set_state(state)
        leds.append(led)
        return led

    yield start
    for led in leds:
        led.stop()


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class TestSolid:
    def test_solid_colour_is_sent_once_not_flooded(self, run_led):
        strip = FakeStrip()
        run_led(strip, DeviceState.ERROR)
        assert wait_for(lambda: "FF0000" in strip.colours())
        time.sleep(0.3)
        assert strip.colours().count("FF0000") == 1

    def test_strip_goes_dark_when_state_returns_to_off(self, run_led):
        # A solid colour stays lit until told otherwise.
        strip = FakeStrip()
        led = run_led(strip, DeviceState.ERROR)
        assert wait_for(lambda: "FF0000" in strip.colours())
        led.set_state(DeviceState.OFF)
        assert wait_for(lambda: strip.colours()[-1] == "idle")

    def test_off_state_leaves_the_strip_alone(self, run_led):
        strip = FakeStrip()
        run_led(strip, DeviceState.OFF)
        time.sleep(0.2)
        assert [c for c in strip.colours() if c != "FFFF00"] in ([], ["idle"])
        count = len(strip.events)
        time.sleep(0.2)
        assert len(strip.events) == count  # nothing more is sent while OFF

    def test_state_change_takes_effect_promptly(self, run_led):
        strip = FakeStrip()
        led = run_led(strip, DeviceState.NO_WIFI_CONFIG)  # 1 s on / 1 s off
        assert wait_for(lambda: "FF00FF" in strip.colours())
        led.set_state(DeviceState.ERROR)
        assert wait_for(lambda: "FF0000" in strip.colours(), timeout=0.5)


class TestBlink:
    def test_fast_blink_alternates(self, run_led, monkeypatch):
        strip = FakeStrip()
        run_led(strip, DeviceState.NO_NETWORK)
        assert wait_for(lambda: strip.colours().count("FF0000") >= 2)
        seq = [c for c in strip.colours() if c != "FFFF00"]
        assert seq[:3] == ["FF0000", "idle", "FF0000"]

    def test_old_firmware_is_never_sent_commands_faster_than_it_can_play_them(self, run_led, monkeypatch):
        # Old firmware blocks ~1.8 s on every colour command; the 0.2 s fast
        # blink overflowed its serial buffer and showed truncated colours.
        monkeypatch.setattr(sl, "LEGACY_MIN_PHASE_SECONDS", 0.3)
        strip = FakeStrip(solid=False)
        run_led(strip, DeviceState.NO_NETWORK)
        assert wait_for(lambda: strip.colours().count("FF0000") >= 2, timeout=3)
        reds = [t for t, c in strip.events if c == "FF0000"]
        assert reds[1] - reds[0] >= 0.55  # on + off phase, each >= the legacy minimum


class TestLifecycle:
    def test_stop_turns_the_strip_off(self):
        strip = FakeStrip()
        led = StatusLED(led_controller=strip)
        led.start()
        led.set_state(DeviceState.ERROR)
        wait_for(lambda: "FF0000" in strip.colours())
        led.stop()
        assert strip.colours()[-1] == "idle"

    def test_strip_errors_do_not_kill_the_thread(self, run_led):
        strip = FakeStrip()
        calls = []

        def flaky(hex_color):
            calls.append(hex_color)
            if len(calls) == 1:
                raise OSError("serial port vanished")
            return True

        strip.show_color = flaky
        led = run_led(strip, DeviceState.NO_NETWORK)
        assert wait_for(lambda: len(calls) >= 2)
        assert led._blink_thread.is_alive()


class TestFirmwareCheck:
    def test_firmware_is_not_asked_on_every_pass(self, run_led):
        # Asking opens the serial port if it is closed; with the ESP32
        # unplugged that would be a failed connect and a log line twice a second.
        strip = FakeStrip()
        asked = []
        strip.supports_solid = lambda: asked.append(1) or True
        run_led(strip, DeviceState.ERROR)
        time.sleep(1.2)
        assert 1 <= len(asked) <= 2
