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
        assert config.long_hold_time == 10.0
        assert config.debounce_time == 0.05
        assert config.pull_up is True
    
    def test_custom_values(self):
        config = ButtonConfig(
            gpio_pin=22,
            long_hold_time=5.0,
            debounce_time=0.1,
            pull_up=False
        )
        assert config.gpio_pin == 22
        assert config.long_hold_time == 5.0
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

        handler = ButtonHandler(ButtonConfig(long_hold_time=60, debounce_time=0.005))
        monkeypatch.setattr(handler, "_is_button_pressed", lambda: True)
        fired = []
        handler.set_on_long_hold(lambda: fired.append("long"))

        handler._running = True
        thread = threading.Thread(target=handler._monitor_loop, daemon=True)
        thread.start()
        real_time.sleep(0.1)
        handler._running = False
        thread.join(timeout=1)
        assert fired == []


class TestTheButtonHasOneJob:
    """The button only resets the stick; a shorter hold used to start pairing mode."""

    @staticmethod
    def hold(handler, seconds):
        import threading
        import time as real_time
        pressed = [True]
        handler._is_button_pressed = lambda: pressed[0]
        handler._running = True
        thread = threading.Thread(target=handler._monitor_loop, daemon=True)
        thread.start()
        real_time.sleep(seconds)
        pressed[0] = False
        real_time.sleep(0.05)
        handler._running = False
        thread.join(timeout=1)

    def test_a_hold_shorter_than_the_reset_hold_does_nothing(self, caplog, monkeypatch):
        import StickCheck.button_handler as bh
        # Each look at the clock is a quarter second later, up to 8 seconds:
        # past the old 3 second pairing hold, short of the 10 second reset.
        ticks = iter(min(i * 0.25, 8.0) for i in range(10**6))
        monkeypatch.setattr(bh.time, "monotonic", lambda: next(ticks))
        handler = ButtonHandler(ButtonConfig(debounce_time=0.002))
        fired = []
        handler.set_on_long_hold(lambda: fired.append("reset"))

        with caplog.at_level("INFO"):
            self.hold(handler, 0.2)

        assert fired == []
        assert "triggering" not in caplog.text

    def test_the_reset_hold_fires_once(self):
        handler = ButtonHandler(ButtonConfig(long_hold_time=0.05, debounce_time=0.005))
        fired = []
        handler.set_on_long_hold(lambda: fired.append("reset"))

        self.hold(handler, 0.25)

        assert fired == ["reset"]

    def test_there_is_no_shorter_hold_to_configure(self):
        assert not hasattr(ButtonConfig(), "hold_time")
        assert not hasattr(ButtonHandler(), "set_on_hold")
