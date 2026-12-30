import logging
import threading
import time
from typing import Callable, Optional
from dataclasses import dataclass
from enum import Enum

log = logging.getLogger(__name__)

try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    log.warning("RPi.GPIO not available - button functionality disabled")


class ButtonState(Enum):
    RELEASED = "released"
    PRESSED = "pressed"
    HELD = "held"


@dataclass
class ButtonConfig:
    gpio_pin: int = 17  # BCM pin number
    # The button's one job is the factory reset, done with a single hold:
    warn_time: float = 5.0     # held this long: warn (the lights blink yellow)
    reset_time: float = 10.0   # held this long: ready (red); letting go resets
    cancel_time: float = 30.0  # still held this long: back out, nothing happens
    debounce_time: float = 0.05  # 50ms debounce
    pull_up: bool = True  # Use internal pull-up resistor


class ButtonHandler:
    def __init__(self, config: ButtonConfig = None):
        self.config = config or ButtonConfig()
        self._running = False
        self._monitor_thread: Optional[threading.Thread] = None
        self._on_warning_callback: Optional[Callable[[], None]] = None
        self._on_ready_callback: Optional[Callable[[], None]] = None
        self._on_cancel_callback: Optional[Callable[[], None]] = None
        self._on_confirm_callback: Optional[Callable[[], None]] = None
        self._on_press_callback: Optional[Callable[[], None]] = None
        self._button_state = ButtonState.RELEASED
        self._press_start_time: Optional[float] = None
        # How far the current hold has got: 0 nothing yet, 1 warned,
        # 2 ready (letting go resets), 3 backed out.
        self._stage = 0
        # A button that is already down when monitoring starts (a shorted
        # wire, a stick packed with the button pressed) is not a hold: it
        # must be seen up once before anything counts.
        self._seen_released = False
        self._confirm_thread: Optional[threading.Thread] = None

    def set_on_warning(self, callback: Callable[[], None]) -> None:
        """Called when the button has been held for `warn_time`."""
        self._on_warning_callback = callback

    def set_on_ready(self, callback: Callable[[], None]) -> None:
        """Called when it has been held for `reset_time`: letting go now confirms."""
        self._on_ready_callback = callback

    def set_on_cancel(self, callback: Callable[[], None]) -> None:
        """Called when a hold that got as far as the warning ends without a reset."""
        self._on_cancel_callback = callback

    def set_on_confirm(self, callback: Callable[[], None]) -> None:
        """Called (on its own thread) when the button is let go after `reset_time`."""
        self._on_confirm_callback = callback

    def set_on_press(self, callback: Callable[[], None]) -> None:
        self._on_press_callback = callback

    def _setup_gpio(self) -> bool:
        if not GPIO_AVAILABLE:
            log.error("GPIO not available on this platform")
            return False

        try:
            GPIO.setmode(GPIO.BCM)
            GPIO.setwarnings(False)

            pull = GPIO.PUD_UP if self.config.pull_up else GPIO.PUD_DOWN
            GPIO.setup(self.config.gpio_pin, GPIO.IN, pull_up_down=pull)

            log.info(f"GPIO pin {self.config.gpio_pin} configured for button input")
            return True
        except Exception as e:
            log.error(f"Failed to setup GPIO: {e}")
            return False

    def _cleanup_gpio(self) -> None:
        if GPIO_AVAILABLE:
            try:
                GPIO.cleanup(self.config.gpio_pin)
            except Exception:
                pass

    def _is_button_pressed(self) -> bool:
        if not GPIO_AVAILABLE:
            return False

        # With pull-up, pressed = LOW (0)
        if self.config.pull_up:
            return GPIO.input(self.config.gpio_pin) == GPIO.LOW
        else:
            return GPIO.input(self.config.gpio_pin) == GPIO.HIGH

    @staticmethod
    def _call(callback: Optional[Callable[[], None]], what: str) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception(f"Button {what} handler failed")

    def _step(self, is_pressed: bool, now: float) -> None:
        """Advance the hold by one reading of the button at monotonic time `now`."""
        if not is_pressed:
            self._seen_released = True
            if self._button_state == ButtonState.RELEASED:
                return
            log.debug("Button released")
            stage = self._stage
            self._button_state = ButtonState.RELEASED
            self._press_start_time = None
            self._stage = 0
            if stage == 2:
                log.warning("Button let go after the full hold - factory reset confirmed")
                if self._on_confirm_callback:
                    # The reset takes seconds and ends in a reboot.
                    self._confirm_thread = threading.Thread(
                        target=self._call, args=(self._on_confirm_callback, "confirm"), daemon=True)
                    self._confirm_thread.start()
            elif stage == 1:
                log.info("Button let go during the warning - no factory reset")
                self._call(self._on_cancel_callback, "cancel")
            return

        if not self._seen_released:
            return

        if self._button_state == ButtonState.RELEASED:
            self._button_state = ButtonState.PRESSED
            # Monotonic: the wall clock can be stepped by days when NTP
            # first syncs, which would read as a very long hold.
            self._press_start_time = now
            self._stage = 0
            log.debug("Button pressed")
            self._call(self._on_press_callback, "press")
            return

        elapsed = now - self._press_start_time
        if self._stage == 0 and elapsed >= self.config.warn_time:
            self._stage = 1
            log.warning(f"Button held for {self.config.warn_time}s - keep holding to factory reset")
            self._call(self._on_warning_callback, "warning")
        if self._stage == 1 and elapsed >= self.config.reset_time:
            self._stage = 2
            self._button_state = ButtonState.HELD
            log.warning(f"Button held for {self.config.reset_time}s - letting go now starts the factory reset")
            self._call(self._on_ready_callback, "ready")
        if self._stage == 2 and elapsed >= self.config.cancel_time:
            self._stage = 3
            log.warning(f"Button still held after {self.config.cancel_time}s - factory reset called off")
            self._call(self._on_cancel_callback, "cancel")

    def _monitor_loop(self) -> None:
        log.info("Button monitor started")
        while self._running:
            self._step(self._is_button_pressed(), time.monotonic())
            time.sleep(self.config.debounce_time)
        log.info("Button monitor stopped")

    def start(self) -> bool:
        if self._running:
            log.warning("Button handler already running")
            return True

        if not self._setup_gpio():
            return False

        self._running = True
        self._seen_released = False
        self._button_state = ButtonState.RELEASED
        self._stage = 0
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name="ButtonMonitor"
        )
        self._monitor_thread.start()
        return True

    def stop(self) -> None:
        log.info("Stopping button handler...")
        self._running = False

        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=1.0)

        self._cleanup_gpio()

    def is_running(self) -> bool:
        return self._running

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
        return False
