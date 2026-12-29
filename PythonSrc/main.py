import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
import argparse
from pathlib import Path
from typing import Callable, Optional

import update_guard  # standard library only: must load even when StickCheck cannot


def guard_startup(check=update_guard.check_and_rollback, execv=os.execv) -> None:
    """
    Undo an auto-update that keeps the service from staying up, before any
    of the updated code is imported. The unit's ExecStartPre does the same;
    this covers devices whose installed unit predates that line.
    """
    try:
        outcome = check()
    except Exception as e:  # never let the safety net block a start
        print(f"update guard failed: {e}", file=sys.stderr, flush=True)
        return
    if outcome == "rolled_back":
        # This process already loaded the new main.py: start over on the old one.
        execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    guard_startup()

from StickCheck import (
    StickCheckScheduler,
    SchedulerConfig,
    BluetoothServer,
    BluetoothServerConfig,
    BluetoothCommandServer,
    LEDController,
    LEDConfig,
    ConfigStore,
    ButtonHandler,
    ButtonConfig,
    factory_reset,
    NetworkWatchdog,
    StatusLED,
    DeviceState,
    SystemdWatchdog,
    is_wifi_configured
)
from StickCheck.auto_update import apply_install_fixups, mark_update_healthy

# Factory reset is ignored for this long after start so a stuck button or a
# floating GPIO pin during boot cannot wipe the device.
FACTORY_RESET_MIN_UPTIME = 60
# The first long hold arms factory reset; the second must follow within this
# long or the arming lapses.
FACTORY_RESET_ARM_SECONDS = 60
# An auto-update is confirmed good once the service has stayed up this long
# (until then update_guard counts starts and rolls back after a few).
UPDATE_CONFIRM_SECONDS = 300
# Seconds between score checks during a live game
LIVE_POLL_SECONDS = 2.0


def setup_logging():
    """Set up logging with rotating file handler (weekly rotation, keep 4 weeks)."""
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # Console handler for systemd/journald
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)
    root_logger.addHandler(console_handler)

    # Rotating file handler - rotate weekly, keep 4 backups. Optional: on a
    # developer machine /var/log may not be writable.
    try:
        log_dir = Path("/var/log/goalstick")
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_dir / "goalstick.log",
            when="W0",  # Rotate on Monday
            interval=1,
            backupCount=4,
            encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.INFO)
        root_logger.addHandler(file_handler)
    except OSError as e:
        root_logger.warning(f"File logging disabled: {e}")

    # Silence noisy httpx logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

setup_logging()

log = logging.getLogger(__name__)


class Service:
    """Owns every long-running component so shutdown is one place."""

    def __init__(self, config: SchedulerConfig):
        self.config = config
        self.scheduler = None
        self.button_handler = None
        self.network_watchdog = None
        self.status_led = None
        self.bt_command_server = None
        # The watchdog is fed only while is_healthy() holds, so a hung
        # scheduler gets the service restarted.
        self.systemd_watchdog = SystemdWatchdog(health_check=self.is_healthy)
        self.pairing_in_progress = False
        self._factory_reset_armed_at: Optional[float] = None
        self.service_start_time = self._now()
        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shut_down = False

    def _now(self) -> float:
        # Monotonic: this device has no RTC, so the wall clock jumps when
        # NTP first syncs.
        return time.monotonic()

    def is_healthy(self) -> bool:
        scheduler = self.scheduler
        return scheduler.is_healthy() if scheduler else True

    def confirm_update_after(self, seconds: float = UPDATE_CONFIRM_SECONDS) -> None:
        """Once we have stayed up for `seconds`, tell update_guard the running code is good."""
        def confirm():
            if self._stop_event.wait(seconds):
                return
            if not self.is_healthy():
                return
            try:
                mark_update_healthy()
            except Exception as e:
                log.warning(f"Could not confirm update: {e}")

        threading.Thread(target=confirm, daemon=True, name="UpdateConfirm").start()

    def _config_changed(self) -> None:
        if self.scheduler:
            self.scheduler.notify_config_changed()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shut_down:
                return
            self._shut_down = True
        log.info("Shutting down...")
        self._stop_event.set()
        for name in ("button_handler", "network_watchdog", "bt_command_server", "scheduler", "status_led"):
            component = getattr(self, name)
            if component:
                try:
                    component.stop()
                except Exception as e:
                    log.warning(f"Error stopping {name}: {e}")
        self.systemd_watchdog.stop()

    def install_signal_handlers(self) -> None:
        def handler(sig, frame):
            log.info(f"Received signal {sig}")
            self._stop_event.set()
            if self.scheduler:
                self.scheduler.stop()
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    # ------------------------------------------------------------------
    # Button
    # ------------------------------------------------------------------

    def _on_button_hold(self) -> None:
        if self.pairing_in_progress:
            log.info("Pairing already in progress, ignoring button hold")
            return

        self.pairing_in_progress = True
        log.info("Button held (3s) - initiating Bluetooth pairing...")
        # The pairing server drives the strip itself (blue blink while waiting,
        # green flash once the app connects). Park the status LED so its blink
        # thread cannot overwrite those colours.
        if self.status_led:
            self.status_led.set_state(DeviceState.OFF)
        try:
            # Stop background BT server to free up the channel
            if self.bt_command_server and self.bt_command_server.is_running():
                log.info("Stopping background Bluetooth server for pairing mode...")
                self.bt_command_server.stop()
            # Let the socket close and any in-flight status LED pattern finish
            time.sleep(1)

            run_pairing_mode(self.config,
                             led_controller=self.scheduler.led_controller if self.scheduler else None,
                             on_config_changed=self._config_changed)
        except Exception:
            log.exception("Pairing mode failed")
        finally:
            self.pairing_in_progress = False
            if self.status_led:
                # Resume the magenta "needs WiFi" blink if we are still unconfigured
                self.status_led.set_state(
                    DeviceState.OFF if is_wifi_configured() else DeviceState.NO_WIFI_CONFIG)
            # Restart background BT server after pairing
            if self.bt_command_server and not self._stop_event.is_set():
                log.info("Restarting background Bluetooth server...")
                self.bt_command_server.start()

    def _on_factory_reset(self) -> None:
        now = self._now()
        elapsed_since_start = now - self.service_start_time
        if elapsed_since_start < FACTORY_RESET_MIN_UPTIME:
            log.warning(f"Factory reset blocked - service started only {elapsed_since_start:.1f}s ago "
                        f"(minimum {FACTORY_RESET_MIN_UPTIME}s required)")
            return

        armed_at = self._factory_reset_armed_at
        if armed_at is None or now - armed_at > FACTORY_RESET_ARM_SECONDS:
            log.warning("Factory reset armed")
            log.warning(f"Release the button and hold it again within {FACTORY_RESET_ARM_SECONDS}s to confirm")
            self._factory_reset_armed_at = now
            return
        self._factory_reset_armed_at = None

        log.warning("Button held (10s) - initiating FACTORY RESET...")
        led = self.scheduler.led_controller if self.scheduler else None
        if factory_reset(led_controller=led):
            log.info("Factory reset complete - rebooting...")
            subprocess.run(["sudo", "reboot"], capture_output=True)
        else:
            log.error("Factory reset failed")

    def setup_button_handler(self):
        btn_config = ButtonConfig(
            gpio_pin=self.config.pairing_button_pin,
            hold_time=self.config.pairing_button_hold_time,
            long_hold_time=self.config.factory_reset_hold_time
        )
        handler = ButtonHandler(config=btn_config)

        # Check initial button state to detect stuck buttons or floating pins
        try:
            import RPi.GPIO as GPIO
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(self.config.pairing_button_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
            if GPIO.input(self.config.pairing_button_pin) == GPIO.LOW:
                log.warning(f"WARNING: Button on GPIO {self.config.pairing_button_pin} is PRESSED at startup!")
                log.warning("This may indicate a stuck button or floating GPIO pin.")
                log.warning(f"Factory reset is DISABLED for {FACTORY_RESET_MIN_UPTIME} seconds to prevent accidental reset.")
            else:
                log.info(f"Button on GPIO {self.config.pairing_button_pin} is in normal state (released)")
        except Exception as e:
            log.debug(f"Could not check initial button state: {e}")

        handler.set_on_hold(self._on_button_hold)
        handler.set_on_long_hold(self._on_factory_reset)

        if handler.start():
            log.info(f"Button handler started on GPIO {self.config.pairing_button_pin}")
            log.info(f"  - Hold {self.config.pairing_button_hold_time}s for pairing mode")
            log.info(f"  - Hold {self.config.factory_reset_hold_time}s for factory reset")
            log.info(f"  - Factory reset requires {FACTORY_RESET_MIN_UPTIME}s uptime + double confirmation")
            self.button_handler = handler
        else:
            log.warning("Button handler could not start - pairing via button disabled")
            self.button_handler = None
        return self.button_handler

    # ------------------------------------------------------------------
    # Modes
    # ------------------------------------------------------------------

    def wait_for_wifi_setup(self, poll_seconds: float = 5) -> bool:
        """
        No WiFi configured: blink magenta until the app has sent a network.

        Returns True once WiFi is set up, False if the service is stopping.
        The Bluetooth listener is already running and accepts a first
        network without the button; the same process then carries on, so the
        app's connection is not cut off.
        """
        log.warning("WiFi not configured - waiting for Bluetooth setup")
        self.status_led.set_state(DeviceState.NO_WIFI_CONFIG)
        self.systemd_watchdog.set_status("Waiting for WiFi configuration")

        while not self._stop_event.wait(poll_seconds):
            # A profile exists from the moment a join is attempted and is
            # removed again if it fails, so wait until nothing is in flight.
            server = self.bt_command_server
            if self.pairing_in_progress or (server and server.is_busy()):
                continue
            if is_wifi_configured():
                log.info("WiFi now configured - starting normal operation")
                self.status_led.set_state(DeviceState.OFF)
                return True
        return False

    def run(self) -> None:
        self.systemd_watchdog.start()
        self.confirm_update_after()
        self.scheduler = StickCheckScheduler(self.config)

        self.status_led = StatusLED()
        self.status_led.set_led_controller(self.scheduler.led_controller)
        self.status_led.start()

        try:
            self.setup_button_handler()

            # Before Bluetooth starts: this may restart bluetoothd
            apply_install_fixups()

            # Bluetooth command server for the app. It runs before WiFi is
            # set up too: that is how a new stick gets its first network.
            self.bt_command_server = BluetoothCommandServer(
                led_controller=self.scheduler.led_controller,
                config_store=self.scheduler.config_store,
                on_config_changed=self._config_changed,
                device_name=self.config.bluetooth_device_name,
            )
            self.bt_command_server.start()
            log.info("Background Bluetooth command server started")

            if not is_wifi_configured() and not self.wait_for_wifi_setup():
                return

            self.scheduler.set_status_led(self.status_led)

            # Network watchdog: restarts WiFi, then reboots (with a cap) if offline
            def on_connectivity(connected: bool):
                if connected:
                    if self.status_led.get_state() == DeviceState.NO_NETWORK:
                        self.status_led.set_state(DeviceState.OFF)
                else:
                    self.status_led.set_state(DeviceState.NO_NETWORK)

            self.network_watchdog = NetworkWatchdog(on_connectivity_change=on_connectivity)
            self.network_watchdog.start()

            # Flash yellow to indicate boot sequence complete
            if self.scheduler.led_controller and self.scheduler.led_controller.is_connected():
                try:
                    log.info("Boot sequence complete - flashing yellow indicator")
                    self.scheduler.led_controller.show_color("AAAA00")
                    time.sleep(2)
                    self.scheduler.led_controller.idle()
                except Exception as e:
                    log.warning(f"Could not send boot complete LED indicator: {e}")

            self.systemd_watchdog.set_status(f"Monitoring team {self.scheduler.get_team()}")
            if not self._stop_event.is_set():
                self.scheduler.start()
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()


def run_pairing_mode(config: SchedulerConfig, led_controller=None,
                     on_config_changed: Optional[Callable[[], None]] = None) -> bool:
    log.info("Entering Bluetooth pairing mode...")

    if led_controller is None:
        led_config = LEDConfig(
            serial_port=config.serial_port,
            baud_rate=config.serial_baud_rate
        )
        led_controller = LEDController(
            config=led_config,
            team_colors_path=config.team_colors_path
        )

    bt_config = BluetoothServerConfig(
        device_name=config.bluetooth_device_name,
        timeout=config.bluetooth_pairing_timeout
    )
    server = BluetoothServer(config=bt_config, led_controller=led_controller)

    def on_config_received(received_config):
        # The server has already validated and saved team/delay/WiFi.
        log.info(f"Received configuration - Team: {received_config.team_abbr}"
                 + (f", WiFi SSID: {received_config.wifi_ssid}" if received_config.wifi_ssid else ""))
        if on_config_changed:
            on_config_changed()

    server.set_config_callback(on_config_received)

    paired = server.start()
    if paired:
        log.info("Bluetooth pairing complete"
                 + ("" if server.last_received_config else " (no configuration sent)"))
        return True
    log.warning("Bluetooth pairing timed out or failed")
    return False


def build_config() -> SchedulerConfig:
    return SchedulerConfig(
        check_interval=LIVE_POLL_SECONDS,
        daily_check_hour=8,  # Check for games at 8 AM daily
    )


def main():
    parser = argparse.ArgumentParser(description="GoalStick - NHL Goal Light Controller")
    parser.add_argument("--pair", action="store_true", help="Enter Bluetooth pairing mode")
    parser.add_argument("--team", type=str, help="Set team abbreviation (e.g., WSH, TOR, NYR)")
    parser.add_argument("--show-team", action="store_true", help="Show currently configured team")
    args = parser.parse_args()

    config = build_config()

    if args.show_team:
        print(f"Currently configured team: {ConfigStore().get_team()}")
        return

    if args.team:
        if ConfigStore().set_team(args.team):
            print(f"Team set to: {args.team.strip().upper()}")
        else:
            print("Failed to save team configuration (expected a 2-3 letter abbreviation)")
            sys.exit(1)
        return

    if args.pair:
        watchdog = SystemdWatchdog()
        watchdog.start()
        try:
            success = run_pairing_mode(config)
        finally:
            watchdog.stop()
        sys.exit(0 if success else 1)

    service = Service(config)
    service.install_signal_handlers()
    service.run()


if __name__ == "__main__":
    main()
