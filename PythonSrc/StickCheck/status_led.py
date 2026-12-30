import logging
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional

log = logging.getLogger(__name__)

# (seconds lit, seconds dark) for the blink patterns
BLINK_PHASES = {"slow_blink": (1.0, 1.0), "fast_blink": (0.2, 0.2)}
# A solid colour is re-sent this often in case the ESP32 was reset meanwhile
SOLID_RESEND_SECONDS = 30.0
# How long the answer to "does the firmware have the solid-colour command" is
# reused. Asking opens the serial port when it is closed, so it is not done
# on every pass.
FIRMWARE_CHECK_SECONDS = 30.0
# Firmware without the solid-colour command plays a ~1.8 s blocking blink for
# every colour it is sent. Sending faster than that overflows its serial
# buffer, so on such firmware no phase is shorter than this, and a "solid"
# colour is re-sent just before its ~10 s animation runs out.
LEGACY_MIN_PHASE_SECONDS = 2.0
LEGACY_SOLID_RESEND_SECONDS = 9.0


class DeviceState(Enum):
    """Device states with corresponding LED strip colors."""
    OFF = "off"                   # LED off - normal operation
    BOOTING = "booting"           # Yellow - starting up
    RESET_WARNING = "reset_warning"  # Yellow fast blink - button held 5 s, keep holding to reset
    RESET_READY = "reset_ready"      # Red fast blink - held 10 s, letting go resets
    ERROR = "error"               # Red solid - error state
    NO_NETWORK = "no_network"     # Red blink - no network connectivity
    NO_WIFI_CONFIG = "no_wifi"    # Magenta blink - WiFi not configured
    UPDATING = "updating"         # Cyan blink - updating


@dataclass 
class StatusLEDConfig:
    """Configuration for status LED (kept for compatibility, not used)."""
    pass


class StatusLED:
    """
    Controls the LED strip to indicate device state.
    Uses the existing LED controller to send colors to the ESP32/LED strip.
    """
    
    # Color definitions as hex strings for LED strip
    # Format: RRGGBB
    COLORS = {
        "off":     "000000",
        "red":     "FF0000",
        "green":   "00FF00",
        "blue":    "0000FF",
        "yellow":  "FFFF00",
        "cyan":    "00FFFF",
        "magenta": "FF00FF",
        "white":   "FFFFFF",
    }
    
    # State to pattern mapping - only special states have LED on
    STATE_PATTERNS = {
        DeviceState.OFF:              ("off", "solid"),
        DeviceState.BOOTING:          ("yellow", "solid"),
        # Same red blink as "no network", but it only follows the yellow
        # warning while the button is held, so it cannot be mistaken for it.
        DeviceState.RESET_WARNING:    ("yellow", "fast_blink"),
        DeviceState.RESET_READY:      ("red", "fast_blink"),
        DeviceState.ERROR:            ("red", "solid"),
        DeviceState.NO_NETWORK:       ("red", "fast_blink"),
        DeviceState.NO_WIFI_CONFIG:   ("magenta", "slow_blink"),
        DeviceState.UPDATING:         ("cyan", "slow_blink"),
    }
    
    def __init__(self, config: StatusLEDConfig = None, led_controller=None):
        self.config = config or StatusLEDConfig()
        self._led_controller = led_controller
        self._current_state: Optional[DeviceState] = None
        self._running = False
        self._blink_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # Set whenever the state changes (or on stop) to cut a wait short
        self._changed = threading.Event()
        # Cached answer from the LED controller: is this the older firmware?
        self._legacy: Optional[bool] = None
        self._legacy_checked_at = 0.0
    
    def set_led_controller(self, led_controller) -> None:
        """Set the LED controller for sending colors to the strip."""
        self._led_controller = led_controller
        self._legacy = None
    
    def _send_color(self, color: str) -> None:
        """Send a color to the LED strip."""
        if not self._led_controller:
            return

        hex_color = self.COLORS.get(color, "000000")
        try:
            if hex_color == "000000":
                self._led_controller.idle()
            else:
                self._led_controller.show_color(hex_color)
        except Exception as e:
            log.debug(f"Could not set status colour: {e}")

    def _legacy_firmware(self) -> bool:
        if not self._led_controller:
            return False
        now = time.monotonic()
        if self._legacy is None or now - self._legacy_checked_at >= FIRMWARE_CHECK_SECONDS:
            try:
                self._legacy = not self._led_controller.supports_solid()
            except Exception:
                self._legacy = True
            self._legacy_checked_at = now
        return self._legacy

    def _wait(self, seconds: float) -> bool:
        """Wait, returning True early if the state changed or stop() was called."""
        return self._changed.wait(seconds)

    def _blink_loop(self) -> None:
        """Background thread driving the strip from the current state."""
        lit = False          # did we leave the strip lit?
        shown = None         # state whose solid colour is currently displayed
        shown_at = 0.0

        while self._running:
            self._changed.clear()
            with self._lock:
                state = self._current_state

            # When OFF (or unset), other code owns the strip. Turn off
            # anything we lit, once, then stay out of the way.
            if state is None or state == DeviceState.OFF:
                if lit:
                    self._send_color("off")
                    lit = False
                shown = None
                self._wait(0.5)
                continue

            color, pattern = self.STATE_PATTERNS.get(state, ("off", "solid"))
            legacy = self._legacy_firmware()

            if pattern == "solid":
                resend = LEGACY_SOLID_RESEND_SECONDS if legacy else SOLID_RESEND_SECONDS
                now = time.monotonic()
                if shown != state or now - shown_at >= resend:
                    self._send_color(color)
                    lit = True
                    shown, shown_at = state, now
                self._wait(0.5)
                continue

            shown = None
            on_seconds, off_seconds = BLINK_PHASES.get(pattern, (1.0, 1.0))
            if legacy:
                on_seconds = max(on_seconds, LEGACY_MIN_PHASE_SECONDS)
                off_seconds = max(off_seconds, LEGACY_MIN_PHASE_SECONDS)

            self._send_color(color)
            lit = True
            if self._wait(on_seconds):
                continue
            self._send_color("off")
            lit = False
            self._wait(off_seconds)

    def start(self) -> bool:
        """Start the status LED controller."""
        if self._running:
            return True

        self._running = True
        self._changed.clear()
        self._blink_thread = threading.Thread(
            target=self._blink_loop,
            daemon=True,
            name="StatusLED"
        )
        self._blink_thread.start()

        log.info("Status LED started (using LED strip)")

        # Start in booting state
        self.set_state(DeviceState.BOOTING)
        return True

    def stop(self) -> None:
        """Stop the status LED controller."""
        self._running = False
        self._changed.set()
        if self._blink_thread and self._blink_thread.is_alive():
            self._blink_thread.join(timeout=3.0)
        # Turn off LED strip
        self._send_color("off")
        log.info("Status LED stopped")

    def set_state(self, state: DeviceState) -> None:
        """Set the current device state."""
        with self._lock:
            if self._current_state != state:
                self._current_state = state
                log.debug(f"Status LED: {state.value}")
                self._changed.set()

    def get_state(self) -> Optional[DeviceState]:
        """Get the current device state."""
        with self._lock:
            return self._current_state
