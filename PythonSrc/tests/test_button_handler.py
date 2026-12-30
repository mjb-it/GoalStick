import pytest
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

# Mock nhlpy before any StickCheck imports
sys.modules['nhlpy'] = MagicMock()

from StickCheck.button_handler import ButtonHandler, ButtonConfig, ButtonState


class TestButtonConfig:
    def test_default_values(self):
        config = ButtonConfig()
        assert config.gpio_pin == 17
        assert config.warn_time == 5.0
        assert config.reset_time == 10.0
        assert config.debounce_time == 0.05
        assert config.pull_up is True
    
    def test_custom_values(self):
        config = ButtonConfig(
            gpio_pin=22,
            reset_time=6.0,
            debounce_time=0.1,
            pull_up=False
        )
        assert config.gpio_pin == 22
        assert config.reset_time == 6.0
        assert config.debounce_time == 0.1
        assert config.pull_up is False


class TestButtonState:
    def test_enum_values(self):
        assert ButtonState.RELEASED.value == "released"
        assert ButtonState.PRESSED.value == "pressed"
        assert ButtonState.HELD.value == "held"


class TestButtonHandler:
    def test_initial_state(self):
        handler = ButtonHandler()
        assert handler._running is False
        assert handler._button_state == ButtonState.RELEASED
        assert handler._press_start_time is None
    
    def test_set_on_press_callback(self):
        handler = ButtonHandler()
        callback = MagicMock()
        
        handler.set_on_press(callback)
        
        assert handler._on_press_callback == callback
    
    @patch('StickCheck.button_handler.GPIO_AVAILABLE', False)
    def test_setup_gpio_not_available(self):
        handler = ButtonHandler()
        result = handler._setup_gpio()
        assert result is False
    
    def test_setup_gpio_success(self):
        import StickCheck.button_handler as btn_mod
        mock_gpio = MagicMock()
        btn_mod.GPIO = mock_gpio
        btn_mod.GPIO_AVAILABLE = True
        
        handler = ButtonHandler()
        result = handler._setup_gpio()
        
        assert result is True
        mock_gpio.setmode.assert_called_once()
        mock_gpio.setup.assert_called_once()
    
    def test_start_fails_without_gpio(self):
        import StickCheck.button_handler as btn_mod
        btn_mod.GPIO_AVAILABLE = False
        
        handler = ButtonHandler()
        result = handler.start()
        
        assert result is False
        assert handler._running is False
    
    def test_stop(self):
        handler = ButtonHandler()
        handler._running = True
        
        handler.stop()
        
        assert handler._running is False
    
    def test_is_running(self):
        handler = ButtonHandler()
        assert handler.is_running() is False
        
        handler._running = True
        assert handler.is_running() is True
    
    def test_is_button_pressed_with_pull_up(self):
        import StickCheck.button_handler as btn_mod
        mock_gpio = MagicMock()
        mock_gpio.LOW = 0
        mock_gpio.HIGH = 1
        mock_gpio.input.return_value = 0  # LOW = pressed with pull-up
        btn_mod.GPIO = mock_gpio
        btn_mod.GPIO_AVAILABLE = True
        
        config = ButtonConfig(pull_up=True)
        handler = ButtonHandler(config=config)
        
        assert handler._is_button_pressed() is True
    
    def test_is_button_not_pressed_with_pull_up(self):
        import StickCheck.button_handler as btn_mod
        mock_gpio = MagicMock()
        mock_gpio.LOW = 0
        mock_gpio.HIGH = 1
        mock_gpio.input.return_value = 1  # HIGH = not pressed with pull-up
        btn_mod.GPIO = mock_gpio
        btn_mod.GPIO_AVAILABLE = True
        
        config = ButtonConfig(pull_up=True)
        handler = ButtonHandler(config=config)
        
        assert handler._is_button_pressed() is False


class TestHoldTiming:
    def test_wall_clock_jump_is_not_mistaken_for_a_long_hold(self, monkeypatch):
        # No RTC: NTP can move the wall clock by days a minute after boot.
        # A button (or floating pin) that is down at that moment must not
        # look as if it had been held for days.
        import threading
        import time as real_time
        import StickCheck.button_handler as bh

        jumping = iter(range(0, 10**9, 100000))
        monkeypatch.setattr(bh.time, "time", lambda: float(next(jumping)))

        handler = ButtonHandler(ButtonConfig(warn_time=30, reset_time=60, debounce_time=0.005))
        pressed = iter([False] + [True] * 10**6)     # a press that starts after the monitor does
        monkeypatch.setattr(handler, "_is_button_pressed", lambda: next(pressed))
        fired = []
        handler.set_on_warning(lambda: fired.append("warning"))
        handler.set_on_ready(lambda: fired.append("ready"))

        handler._running = True
        thread = threading.Thread(target=handler._monitor_loop, daemon=True)
        thread.start()
        real_time.sleep(0.1)
        handler._running = False
        thread.join(timeout=1)
        assert fired == []


class TestResetHold:
    """
    One hold resets the stick: yellow at 5 seconds as a warning, red at 10
    seconds, and the reset starts when the button is let go.
    """

    @staticmethod
    def handler():
        h = ButtonHandler(ButtonConfig())
        h.events = []
        h.set_on_warning(lambda: h.events.append("warning"))
        h.set_on_ready(lambda: h.events.append("ready"))
        h.set_on_cancel(lambda: h.events.append("cancel"))
        h.set_on_confirm(lambda: h.events.append("reset"))
        h._step(False, 0.0)          # the button is up when the monitor starts
        return h

    @staticmethod
    def hold(h, start, seconds, step=0.25):
        """Hold the button from `start` for `seconds`, then let go."""
        t = start
        while t < start + seconds:
            h._step(True, t)
            t += step
        h._step(True, start + seconds)
        h._step(False, start + seconds + step)
        if h._confirm_thread is not None:       # the reset runs on its own thread
            h._confirm_thread.join(timeout=2)

    def test_nothing_happens_before_five_seconds(self):
        h = self.handler()
        self.hold(h, 1.0, 4.5)
        assert h.events == []

    def test_warning_at_five_seconds(self):
        h = self.handler()
        h._step(True, 1.0)
        h._step(True, 5.9)
        assert h.events == []
        h._step(True, 6.0)
        assert h.events == ["warning"]

    def test_letting_go_during_the_warning_cancels(self):
        h = self.handler()
        self.hold(h, 1.0, 7.0)
        assert h.events == ["warning", "cancel"]

    def test_ready_at_ten_seconds_but_no_reset_while_held(self):
        h = self.handler()
        h._step(True, 1.0)
        h._step(True, 6.0)
        h._step(True, 11.0)
        h._step(True, 15.0)
        assert h.events == ["warning", "ready"]

    def test_letting_go_after_ten_seconds_resets(self):
        h = self.handler()
        self.hold(h, 1.0, 10.5)
        assert h.events == ["warning", "ready", "reset"]

    def test_each_stage_fires_once(self):
        h = self.handler()
        self.hold(h, 1.0, 12.0, step=0.05)
        assert h.events == ["warning", "ready", "reset"]

    def test_holding_on_far_too_long_backs_out(self):
        # Something leaning on the button, or a change of mind: there has
        # to be a way out that is not a wipe.
        h = self.handler()
        self.hold(h, 1.0, h.config.cancel_time + 1)
        assert h.events == ["warning", "ready", "cancel"]

    def test_a_new_hold_after_backing_out_works(self):
        h = self.handler()
        self.hold(h, 1.0, 7.0)
        self.hold(h, 20.0, 10.5)
        assert h.events == ["warning", "cancel", "warning", "ready", "reset"]

    def test_a_button_already_down_at_start_is_ignored(self):
        # Packed in a box with the button pressed, or a shorted wire: being
        # let go later must not wipe the stick.
        h = ButtonHandler(ButtonConfig())
        events = []
        for setter in (h.set_on_warning, h.set_on_ready, h.set_on_cancel, h.set_on_confirm):
            setter(lambda: events.append("x"))
        h._step(True, 0.0)
        h._step(True, 6.0)
        h._step(True, 12.0)
        h._step(False, 12.5)
        assert events == []

    def test_a_real_press_after_that_still_works(self):
        h = ButtonHandler(ButtonConfig())
        events = []
        h.set_on_confirm(lambda: events.append("reset"))
        h._step(True, 0.0)
        h._step(False, 3.0)
        self.hold(h, 4.0, 10.5)
        assert events == ["reset"]

    def test_the_two_hold_api_is_gone(self):
        assert not hasattr(ButtonHandler(), "set_on_long_hold")
        assert not hasattr(ButtonConfig(), "long_hold_time")
