import os
import subprocess
import time
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional
from dataclasses import dataclass
from . import maintenance
from .scorekeeper import GameSchedule, ScoreKeeper, NoGamesToday, EASTERN_TZ
from .game_clock import GameClock, celebration_wait
from .led_controller import LEDController, LEDConfig
from .config_store import ConfigStore
from .esp32_reset import ESP32Reset, ResetConfig
from .auto_update import (
    updates_available, update_code, run_system_updates, is_overlay_active,
    disable_overlay_for_update, enable_overlay_after_update, overlay_reenable_pending,
    updates_held, UPDATE_HOLD_PATH,
    clear_overlay_reenable, check_esp32_changes, update_esp32_firmware,
    code_check_due, record_code_check, system_update_due, record_system_update,
    apply_install_fixups,
)

log = logging.getLogger(__name__)

# How long to pause after an unexpected error in the daily cycle before
# trying again, so a persistent fault (e.g. API outage) does not spin.
ERROR_BACKOFF_SECONDS = 60
# Maximum single sleep; the wall clock is re-read between chunks so an NTP
# step (common right after boot on a Pi with no RTC) cannot push the next
# daily check out by a day.
MAX_SLEEP_CHUNK_SECONDS = 60
# A wall clock that moves this much more or less than the monotonic clock
# during one sleep was stepped (NTP after boot; the Pi has no RTC). Whatever
# was planned before the step may be for the wrong day.
CLOCK_JUMP_SECONDS = 120
# The schedule could not be fetched (no network yet, API down): retry at
# this interval, doubling up to the maximum, for as long as it takes.
SCHEDULE_RETRY_INITIAL_SECONDS = 15
SCHEDULE_RETRY_MAX_SECONDS = 300
# Longest wait between score checks while the API is failing.
MAX_POLL_BACKOFF_SECONDS = 30
# While waiting for the game, check as often as during it from the scheduled
# start until this long after: the puck usually drops 5-15 minutes late, and
# the game clock must be seen running in the opening seconds for a period
# start to be placed (see game_clock.py).
FAST_START_CHECK_MINUTES = 30
# Stop monitoring this long after the scheduled start even if the game never
# reports a final state, so a stuck game cannot swallow the following days.
MAX_GAME_HOURS = 6
# How long the ESP32 plays a celebration; the strip is left alone for this
# long after the last one before it is switched to idle.
CELEBRATION_SECONDS = 12
# System package upgrades can take half an hour on a Pi Zero; never start
# one this close to puck drop.
SYSTEM_UPDATE_MIN_HOURS_BEFORE_GAME = 3
# The systemd watchdog stops being fed when the scheduler loop has not
# reported in for this long (outside maintenance).
HEARTBEAT_MAX_SILENCE_SECONDS = 300
HEARTBEAT_SLEEP_CHUNK_SECONDS = 30

_TIMESYNC_FLAG = Path("/run/systemd/timesync/synchronized")


class ScheduleUnavailable(Exception):
    """Today's schedule could not be fetched; says nothing about whether there is a game."""


def time_is_synchronized() -> Optional[bool]:
    """
    Whether the system clock has been set from the network since boot.
    Returns None where that cannot be told (not a systemd machine).
    """
    if _TIMESYNC_FLAG.exists():
        return True
    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    answer = result.stdout.strip().lower()
    if answer == "yes":
        return True
    if answer == "no":
        return False
    return None


@dataclass
class SchedulerConfig:
    team_abbr: str = None  # If None, will load from persistent config
    check_interval: float = 2.0  # seconds during live game
    pre_game_check_interval: float = 30.0  # seconds when waiting for game to start
    daily_check_hour: int = 8  # hour to check for games (24-hour format)
    pre_game_wake_minutes: int = 5  # minutes before game to wake up
    api_timeout: int = 10  # seconds for API timeouts
    max_retries: int = 3  # retry attempts for API calls
    # LED controller settings
    serial_port: str = "/dev/serial0"  # Default UART on Raspberry Pi
    serial_baud_rate: int = 115200
    team_colors_path: str = None  # Path to team_colors.json, None for default
    # Bluetooth settings
    bluetooth_device_name: str = None  # None: GoalStick-XXXX from the Bluetooth address
    # Button settings
    button_pin: int = 17  # BCM GPIO pin of the button
    factory_reset_warning_time: float = 5.0  # Seconds held before the yellow warning
    factory_reset_hold_time: float = 10.0  # Seconds held before letting go resets
    # ESP32 reset settings
    esp32_reset_pin: int = 27  # BCM GPIO pin connected to ESP32 EN pin
    esp32_reset_retries: int = 2  # Number of reset attempts before giving up
    # Seconds to wait at start for the clock to be set from the network
    time_sync_timeout: float = 90.0


class HockeySeasonDetector:
    @staticmethod
    def is_hockey_season(date: datetime = None) -> bool:
        if date is None:
            date = datetime.now()
        
        year = date.year
        month = date.month
        
        # NHL season typically runs from October to June
        # Pre-season starts in September, regular season October-April, playoffs May-June
        if month >= 10 or month <= 6:
            return True
        elif month == 9:
            # September - assume pre-season starts around mid-September
            return date.day >= 15
        else:
            return False


class StickCheckScheduler:
    # Give up waiting for a game to start this long after its scheduled time
    MAX_WAIT_FOR_START_MINUTES = 180

    def __init__(self, config: SchedulerConfig = None):
        self.config = config or SchedulerConfig()
        self.game_schedule: Optional[GameSchedule] = None
        self.scorekeeper: Optional[ScoreKeeper] = None
        self.running = False
        
        # Initialize persistent config store
        self.config_store = ConfigStore()
        
        # A team given in the config is fixed; otherwise follow the stored
        # one, which the app can change at any time.
        self._team_pinned = self.config.team_abbr is not None
        # The team today's schedule was fetched for
        self.game_team: Optional[str] = None

        # Load team from persistent storage if not specified
        if self.config.team_abbr is None:
            self.config.team_abbr = self.config_store.get_team()
            log.info(f"Loaded team from persistent config: {self.config.team_abbr}")
        
        # Initialize LED controller
        led_config = LEDConfig(
            serial_port=self.config.serial_port,
            baud_rate=self.config.serial_baud_rate
        )
        self.led_controller = LEDController(
            config=led_config,
            team_colors_path=self.config.team_colors_path
        )
        
        # Initialize ESP32 reset controller
        reset_config = ResetConfig(reset_pin=self.config.esp32_reset_pin)
        self.esp32_reset = ESP32Reset(config=reset_config)
        
        # Wakes the sleeping main loop promptly on stop() or a cycle restart
        self._wake_event = threading.Event()
        # Set when the current daily cycle should be abandoned and re-planned
        self._restart_cycle = threading.Event()
        self._last_beat = self._monotonic()
        self._celebration_timers: List[threading.Timer] = []
        # Works out when goals and period starts really happened. Shared
        # with the Bluetooth server, which asks it about period starts.
        self.game_clock = GameClock()
        self._last_celebration: Optional[float] = None

        # Status LED (set externally via set_status_led)
        self._status_led = None
    
    def set_status_led(self, status_led) -> None:
        """Set the status LED controller for state updates."""
        self._status_led = status_led
    
    def _update_status(self, state) -> None:
        """Update the status LED if available."""
        if self._status_led:
            from .status_led import DeviceState
            self._status_led.set_state(state)
    
    def set_team(self, team_abbr: str) -> bool:
        team_abbr = team_abbr.upper()
        if self.config_store.set_team(team_abbr):
            self.config.team_abbr = team_abbr
            log.info(f"Team updated to: {team_abbr}")
            return True
        return False
    
    def get_team(self) -> str:
        return self.config.team_abbr
        
    # ------------------------------------------------------------------
    # Clocks, heartbeat and sleeping
    # ------------------------------------------------------------------

    def _wall_time(self) -> float:
        return time.time()

    def _monotonic(self) -> float:
        return time.monotonic()

    def _beat(self) -> None:
        """Record that the scheduler loop is alive (see is_healthy)."""
        self._last_beat = self._monotonic()

    def is_healthy(self) -> bool:
        """
        False when the scheduler loop has stopped reporting in. The systemd
        watchdog thread asks this before each ping, so a hung loop gets the
        service restarted instead of sitting there with the watchdog fed.
        """
        if not self.running or maintenance.in_progress():
            return True
        return self._monotonic() - self._last_beat < HEARTBEAT_MAX_SILENCE_SECONDS

    def _active(self) -> bool:
        """True while the current cycle should carry on."""
        return self.running and not self._restart_cycle.is_set()

    def request_cycle_restart(self) -> None:
        """Abandon the current daily cycle and plan again from the top."""
        self._restart_cycle.set()
        self._wake_event.set()

    def cycle_restart_requested(self) -> bool:
        return self._restart_cycle.is_set()

    def _refresh_team(self) -> None:
        if self._team_pinned:
            return
        team = self.config_store.get_team()
        if team != self.config.team_abbr:
            log.info(f"Team changed: {self.config.team_abbr} -> {team}")
            self.config.team_abbr = team

    def notify_config_changed(self) -> None:
        """
        Called when the app saved new settings. A new team needs a new
        schedule; the TV delay is read fresh at every goal.
        """
        if self._team_pinned:
            return
        if self.config_store.get_team() != self.config.team_abbr:
            log.info("Team changed in settings - re-planning today")
            self.request_cycle_restart()

    def _sleep(self, seconds: float) -> None:
        """Sleep that returns early when stop() or a cycle restart is requested."""
        self._beat()
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._wake_event.wait(min(remaining, HEARTBEAT_SLEEP_CHUNK_SECONDS)):
                break
            self._beat()
        self._beat()

    def _sleep_until_time(self, target_time: datetime) -> bool:
        """
        Sleep until the wall clock reaches `target_time`.

        Returns True when it did. Returns False when the wait was cut short:
        the scheduler was stopped, a cycle restart was requested, or the
        wall clock was stepped while we slept, in which case the caller
        should plan again, since what it planned may be for the wrong day.
        """
        announced = False
        while self.running:
            if self._restart_cycle.is_set():
                return False
            now = datetime.now()
            remaining = (target_time - now).total_seconds()
            if remaining <= 0:
                return True
            if not announced:
                log.info(f"Sleeping for {remaining:.0f} seconds until {target_time.strftime('%Y-%m-%d %H:%M:%S')}")
                announced = True

            wall_before, mono_before = self._wall_time(), self._monotonic()
            self._sleep(min(remaining, MAX_SLEEP_CHUNK_SECONDS))
            jump = (self._wall_time() - wall_before) - (self._monotonic() - mono_before)
            if abs(jump) > CLOCK_JUMP_SECONDS:
                log.warning(f"System clock jumped by {jump:+.0f}s - re-planning")
                return False
        return False

    def _sleep_until_daily_check(self) -> bool:
        now = datetime.now()
        target_time = now.replace(
            hour=self.config.daily_check_hour,
            minute=0,
            second=0,
            microsecond=0
        )

        # If target time has passed today, set it for tomorrow
        if target_time <= now:
            target_time += timedelta(days=1)

        return self._sleep_until_time(target_time)

    def _sleep_until_game_start(self) -> bool:
        if not self.game_schedule or not self.game_schedule.my_game_today:
            return True

        game_start = datetime.fromtimestamp(self.game_schedule.my_game_today.scheduled_timestamp)

        # Wake up configured minutes before game start
        wake_time = game_start - timedelta(minutes=self.config.pre_game_wake_minutes)
        return self._sleep_until_time(wake_time)

    def _wait_for_time_sync(self) -> bool:
        """
        Give the clock a chance to be set before the first schedule fetch.
        The Pi has no RTC: straight after boot the date can be days old,
        which fetches the wrong day's schedule and fails TLS validation.
        Returns False if the timeout passed with the clock still unset.
        """
        timeout = self.config.time_sync_timeout
        if timeout <= 0:
            return True
        deadline = self._monotonic() + timeout
        announced = False
        while self.running:
            synced = time_is_synchronized()
            if synced is None or synced:
                return True
            if self._monotonic() >= deadline:
                log.warning(f"Clock still not synchronized after {timeout:.0f}s - continuing anyway")
                return False
            if not announced:
                log.info("Waiting for the system clock to be synchronized...")
                announced = True
            self._sleep(2)
        return False

    # ------------------------------------------------------------------
    # Schedule
    # ------------------------------------------------------------------

    def _setup_today_game(self) -> bool:
        """
        Fetch today's schedule. Returns True if our team plays, False if it
        does not. Raises ScheduleUnavailable when the schedule could not be
        fetched, which is not the same as "no game".
        """
        team = self.config.team_abbr
        last_error: Optional[Exception] = None
        for attempt in range(self.config.max_retries):
            try:
                self.game_schedule = GameSchedule(team)
                self.game_team = team
                if self.game_schedule.my_game_today:
                    self.scorekeeper = ScoreKeeper(
                        self.game_schedule.my_game_today,
                        game_clock=self.game_clock,
                        fresh_feed=True,
                        monotonic=self._monotonic,
                    )
                    game = self.game_schedule.my_game_today
                    game_time = datetime.fromtimestamp(game.scheduled_timestamp, tz=EASTERN_TZ).strftime('%I:%M %p %Z')
                    log.info(f"Found game today: {game.away_team} vs {game.home_team} at {game_time}")
                    return True
                else:
                    self.scorekeeper = None
                    log.info(f"No game for {team} today")
                    return False
            except NoGamesToday as e:
                self.game_schedule = None
                self.scorekeeper = None
                log.info(f"No games today: {e}")
                return False
            except Exception as e:
                last_error = e
                if attempt < self.config.max_retries - 1:
                    log.warning(f"Attempt {attempt + 1} failed, retrying: {e}")
                    time.sleep(2 ** attempt)  # Exponential backoff
        raise ScheduleUnavailable(str(last_error))

    def _find_today_game(self) -> bool:
        """
        Like _setup_today_game, but keeps trying while the schedule cannot be
        fetched. After a power cut the Pi is up minutes before the router;
        giving up here would write off tonight's game.
        """
        delay = SCHEDULE_RETRY_INITIAL_SECONDS
        while self._active():
            try:
                return self._setup_today_game()
            except ScheduleUnavailable as e:
                log.warning(f"Could not fetch today's schedule ({e}) - retrying in {delay}s")
                self._sleep(delay)
                delay = min(delay * 2, SCHEDULE_RETRY_MAX_SECONDS)
        return False

    # ------------------------------------------------------------------
    # ESP32
    # ------------------------------------------------------------------

    def _check_esp32_health(self) -> bool:
        log.info("Performing ESP32 health check...")
        
        if not self.led_controller.connect():
            log.error("Could not connect to ESP32")
            return False
        
        if self.led_controller.ping():
            log.info("ESP32 is responsive and ready")
            return True
        else:
            log.warning("ESP32 did not respond to ping")
            return False
    
    def _ensure_esp32_ready(self) -> bool:
        for attempt in range(self.config.esp32_reset_retries + 1):
            if self._check_esp32_health():
                return True
            
            if attempt < self.config.esp32_reset_retries:
                log.warning(f"ESP32 health check failed, attempting reset ({attempt + 1}/{self.config.esp32_reset_retries})...")
                
                # Disconnect serial before reset
                self.led_controller.disconnect()
                
                # Reset ESP32
                if self.esp32_reset.reset():
                    log.info("ESP32 reset complete, retrying health check...")
                else:
                    log.error("ESP32 reset failed")
        
        log.error("ESP32 could not be recovered after reset attempts")
        return False
    
    # ------------------------------------------------------------------
    # Live game
    # ------------------------------------------------------------------

    def _fire_celebration(self, team: str) -> None:
        try:
            self._last_celebration = self._monotonic()
            self.led_controller.celebrate(team)
        except Exception:
            log.exception("Celebration failed")

    def _celebrate(self, team: str, delay: float) -> None:
        """Celebrate now, or after `delay` seconds without holding up the score checks."""
        if delay <= 0:
            self._fire_celebration(team)
            return
        timer = threading.Timer(delay, self._fire_celebration, args=(team,))
        timer.daemon = True
        timer.start()
        self._celebration_timers.append(timer)

    def _celebration_wait(self) -> float:
        """
        How long to hold the celebration of the goal just found, so that it
        lands when the goal shows on the TV (see game_clock.py).
        """
        tv_delay = self.config_store.get_celebration_delay()
        goal_at = self.scorekeeper.last_goal_time
        now = self._monotonic()
        wait = celebration_wait(now, goal_at, tv_delay)
        if goal_at is None:
            log.info(f"Goal could not be placed on the game clock - TV delay {tv_delay}s, "
                     f"celebrating in {wait:.0f}s")
        else:
            log.info(f"Goal was scored {now - goal_at:.0f}s ago - TV delay {tv_delay}s, "
                     f"celebrating in {wait:.0f}s")
        return wait

    def _poll_wait(self, wait: float) -> float:
        """
        `wait`, stretched while the API is failing so an outage or a rate
        limit is not hammered twice a second.
        """
        errors = self.scorekeeper.consecutive_errors
        if errors:
            wait = min(MAX_POLL_BACKOFF_SECONDS, max(wait, 1.0) * (2 ** min(errors, 8)))
        return wait

    def _pre_game_interval(self) -> float:
        """Seconds between checks while waiting for the game to start."""
        start = self.scorekeeper.my_game.scheduled_timestamp
        if start <= self._wall_time() <= start + FAST_START_CHECK_MINUTES * 60:
            return self.config.check_interval
        return self.config.pre_game_check_interval

    def _finish_celebrations(self) -> None:
        """
        Let delayed celebrations fire and the last one play out before the
        strip is idled. A game-winning goal is followed by FINAL within
        seconds; idling straight away would cut that celebration off.
        """
        timers, self._celebration_timers = self._celebration_timers, []
        for timer in timers:
            if not self.running:
                timer.cancel()
                continue
            while self.running and timer.is_alive():
                timer.join(timeout=1.0)
                self._beat()
        if self._last_celebration is not None and self.running:
            remaining = CELEBRATION_SECONDS - (self._monotonic() - self._last_celebration)
            if remaining > 0:
                self._sleep(remaining)
        self._last_celebration = None

    def _monitor_live_game(self) -> None:
        if not self.scorekeeper:
            return

        log.info("Starting live game monitoring")
        goals_detected = 0
        team = self.game_team or self.config.team_abbr
        deadline = (max(self.scorekeeper.my_game.scheduled_timestamp, self._wall_time())
                    + MAX_GAME_HOURS * 3600)

        # Health check ESP32 before game monitoring, reset if needed
        if not self._ensure_esp32_ready():
            log.warning("ESP32 not available, continuing without lights")

        try:
            game_in_play = True
            check_count = 0
            while self._active() and game_in_play:
                scored, game_in_play = self.scorekeeper.check_for_goal()
                self._beat()
                check_count += 1

                if scored:
                    goals_detected += 1
                    game = self.scorekeeper.my_game
                    log.info(f"GOAL! {game.away_team} vs {game.home_team} - Goal #{goals_detected}")
                    self._celebrate(team, self._celebration_wait())

                if check_count % 30 == 0:
                    log.info(f"Monitoring... (score: {self.scorekeeper.last_score})")

                if not game_in_play:
                    break

                if self._wall_time() > deadline:
                    log.warning(f"Game not final {MAX_GAME_HOURS}h after its start - giving up on it")
                    break

                self._sleep(self._poll_wait(self.config.check_interval))
        finally:
            self._finish_celebrations()
            # Clean up LED controller
            self.led_controller.idle()
            self.led_controller.disconnect()

        if goals_detected > 0:
            log.info(f"Game monitoring complete. Detected {goals_detected} goals!")
        else:
            log.info("Game monitoring complete. No goals detected.")

    def _wait_for_game_start(self) -> bool:
        """Wait for game to actually start. Returns True if game started, False if gave up."""
        if not self.scorekeeper:
            return False

        log.info(f"Waiting for game to start (checking every {self.config.pre_game_check_interval:.0f} seconds, "
                 f"every {self.config.check_interval:.0f} around the scheduled start)...")
        # Measured against the clock rather than counted in checks, so a
        # network outage around puck drop does not use up the allowance.
        deadline = (self.scorekeeper.my_game.scheduled_timestamp
                    + self.MAX_WAIT_FOR_START_MINUTES * 60)

        while self._active():
            if self.scorekeeper.is_in_play():
                log.info("Game has started!")
                return True
            if self.scorekeeper.has_ended:
                log.info("Game is final, postponed or cancelled - nothing to monitor")
                return False
            if self._wall_time() > deadline:
                log.warning("Game did not start within expected time")
                return False
            self._sleep(self._poll_wait(self._pre_game_interval()))

        return False

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def _reboot(self) -> None:
        subprocess.run(["sudo", "reboot"], capture_output=True)

    def _apply_code_update(self) -> bool:
        """Install the fetched update (and new ESP32 firmware). True if code changed."""
        if not update_code():
            return False
        if check_esp32_changes():
            log.info("ESP32 code changed - updating firmware...")
            # Free the serial port for the flasher
            self.led_controller.disconnect()
            if update_esp32_firmware():
                log.info("ESP32 firmware updated successfully")
            else:
                log.warning("ESP32 firmware update failed")
        apply_install_fixups()
        return True

    def _run_code_update(self) -> None:
        """Check for new GoalStick code (once a day) and install it."""
        try:
            if updates_held():
                log.info(f"Updates are on hold ({UPDATE_HOLD_PATH} exists) - not checking for new code")
                return
            overlay_active = is_overlay_active()
            reenable_overlay = overlay_reenable_pending()

            if reenable_overlay and overlay_active:
                # We asked for a read-write boot and did not get one. Trying
                # again would reboot the device on every start.
                log.error("Read-only overlay is still active after an attempt to disable it for an "
                          "update - skipping updates until this is fixed by hand")
                return

            if reenable_overlay:
                # Booted read-write to take an update: do it, then go back
                # to read-only whether or not it worked.
                with maintenance.in_maintenance("code update"):
                    available = updates_available()
                    if available is not None:
                        record_code_check()
                    if available:
                        log.info("GoalStick updates available")
                        self._apply_code_update()
                    if enable_overlay_after_update():
                        clear_overlay_reenable()
                        log.info("Rebooting back into read-only mode...")
                        self._reboot()
                return

            if not code_check_due():
                return
            available = updates_available()
            if available is None:
                return  # could not check; still due, try again next cycle
            record_code_check()
            if not available:
                return

            log.info("GoalStick updates available")
            if overlay_active:
                log.info("Disabling overlay for update (will reboot twice)...")
                if disable_overlay_for_update():
                    log.info("Rebooting to apply updates...")
                    self._reboot()
                return

            with maintenance.in_maintenance("code update"):
                updated = self._apply_code_update()
            if updated:
                log.info("Restarting service to apply updates...")
                subprocess.run(
                    ["sudo", "systemctl", "restart", "goalstick"],
                    capture_output=True,
                    text=True
                )
                # If we reach here, restart failed (normally this process is killed)
                log.error("Service restart may have failed - continuing with old code")

        except Exception as e:
            log.error(f"Error during code update: {e}")

    def _run_system_update_if_due(self) -> None:
        """Weekly system package upgrade, kept well clear of game time."""
        try:
            if updates_held():
                log.info(f"Updates are on hold ({UPDATE_HOLD_PATH} exists) - leaving system packages alone")
                return
            if not system_update_due(self._wall_time()):
                return
            if is_overlay_active():
                log.debug("Skipping system updates - overlay active")
                return

            game = self.game_schedule.my_game_today if self.game_schedule else None
            if game is not None:
                hours_to_game = (game.scheduled_timestamp - self._wall_time()) / 3600
                if hours_to_game < SYSTEM_UPDATE_MIN_HOURS_BEFORE_GAME:
                    log.info("System updates are due but today's game is too close - postponing")
                    return

            log.info("Running weekly system updates...")
            with maintenance.in_maintenance("system update"):
                ok = run_system_updates()
            if ok:
                record_system_update(self._wall_time())
        except Exception as e:
            log.error(f"Error during system updates: {e}")

    # ------------------------------------------------------------------
    # Daily cycle
    # ------------------------------------------------------------------

    def run_daily_cycle(self) -> None:
        from .status_led import DeviceState

        self._restart_cycle.clear()
        if self.running:
            self._wake_event.clear()
        if not self.running:
            # stop() raced with the clear above
            self._wake_event.set()
            return

        # Clear boot state and run updates silently
        self._update_status(DeviceState.OFF)
        self._refresh_team()
        self._run_code_update()

        if not HockeySeasonDetector.is_hockey_season():
            log.info("Not hockey season - sleeping until tomorrow")
            self.game_schedule = None
            self._run_system_update_if_due()
            self._sleep_until_daily_check()
            return

        log.info("Starting daily check for games")

        game_today = self._find_today_game()
        if not self._active():
            return
        self._run_system_update_if_due()

        if game_today:
            # Game found today - waiting for game time. A clock jump or a
            # team change while waiting means this plan is stale.
            if not self._sleep_until_game_start():
                return

            # Wait for game to actually start (with slower polling)
            if self._wait_for_game_start():
                self._monitor_live_game()
                if not self._active():
                    return
                log.info("Game ended - sleeping until tomorrow's check")
            else:
                if not self._active():
                    return
                log.info("Game not in progress or already finished")
        else:
            # No game today, sleep until tomorrow
            log.info("No game to monitor today")

        self._sleep_until_daily_check()

    def start(self) -> None:
        log.info(f"Starting StickCheck scheduler for team: {self.config.team_abbr}")
        self.running = True
        self._wake_event.clear()
        self._beat()

        try:
            self._wait_for_time_sync()
            while self.running:
                try:
                    self.run_daily_cycle()
                except KeyboardInterrupt:
                    raise
                except Exception:
                    # Never let one bad cycle (API error, serial hiccup, bad
                    # schedule payload) take the whole service down.
                    log.exception(f"Scheduler cycle failed - retrying in {ERROR_BACKOFF_SECONDS}s")
                    self._sleep(ERROR_BACKOFF_SECONDS)
        except KeyboardInterrupt:
            log.info("Scheduler stopped by user")
        finally:
            self.running = False
            log.info("Scheduler stopped")

    def stop(self) -> None:
        log.info("Stopping scheduler...")
        self.running = False
        self._wake_event.set()
        for timer in self._celebration_timers:
            timer.cancel()
