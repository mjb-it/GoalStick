import sys
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

import StickCheck.scheduler as sched_mod
from StickCheck import auto_update, maintenance
from StickCheck.scheduler import StickCheckScheduler, SchedulerConfig, ScheduleUnavailable
from StickCheck.scorekeeper import NoGamesToday


@pytest.fixture
def scheduler(monkeypatch):
    store = MagicMock()
    store.get_team.return_value = "WSH"
    store.get_celebration_delay.return_value = 0
    monkeypatch.setattr(sched_mod, "ConfigStore", lambda: store)
    monkeypatch.setattr(sched_mod, "LEDController", lambda **kw: MagicMock())
    monkeypatch.setattr(sched_mod, "ESP32Reset", lambda **kw: MagicMock())
    s = StickCheckScheduler(SchedulerConfig(pre_game_check_interval=0.01, check_interval=0.01, time_sync_timeout=0))
    s.running = True
    s.store = store
    return s


class FakeClock:
    """Wall and monotonic clocks the test moves by hand."""

    def __init__(self, scheduler, monkeypatch, wall=1_800_000_000.0):
        self.wall = wall
        self.mono = 1000.0
        monkeypatch.setattr(scheduler, "_wall_time", lambda: self.wall)
        monkeypatch.setattr(scheduler, "_monotonic", lambda: self.mono)

    def advance(self, seconds, jump=0.0):
        self.mono += seconds
        self.wall += seconds + jump


class TestSleep:
    def test_sleep_until_time_recomputes_against_wall_clock(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod, "MAX_SLEEP_CHUNK_SECONDS", 0.01)
        sleeps = []
        monkeypatch.setattr(scheduler, "_sleep", lambda s: sleeps.append(s))

        # Clock "jumps" forward past the target after the first chunk
        base = datetime(2026, 1, 1, 7, 59, 0)
        times = iter([base, base + timedelta(hours=5)])
        monkeypatch.setattr(sched_mod, "datetime", MagicMock(now=lambda: next(times)))

        assert scheduler._sleep_until_time(base + timedelta(minutes=1)) is True
        assert len(sleeps) == 1  # woke immediately once the clock passed the target

    def test_sleep_until_time_reports_a_clock_jump(self, scheduler, monkeypatch):
        # NTP steps the clock while we sleep: the caller must re-plan, because
        # whatever it decided was based on the wrong date.
        clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: clock.advance(s, jump=-3 * 86400))
        assert scheduler._sleep_until_time(datetime.now() + timedelta(hours=1)) is False

    def test_sleep_until_time_ignores_ordinary_drift(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(sched_mod, "MAX_SLEEP_CHUNK_SECONDS", 0.01)
        target = datetime.now() + timedelta(seconds=0.03)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: (clock.advance(s, jump=0.5), time.sleep(s)))
        assert scheduler._sleep_until_time(target) is True

    def test_sleep_until_time_stops_for_a_cycle_restart(self, scheduler, monkeypatch):
        scheduler.request_cycle_restart()
        slept = []
        monkeypatch.setattr(scheduler, "_sleep", lambda s: slept.append(s))
        assert scheduler._sleep_until_time(datetime.now() + timedelta(hours=1)) is False
        assert slept == []

    def test_sleep_until_time_in_past_returns(self, scheduler, monkeypatch):
        called = []
        monkeypatch.setattr(scheduler, "_sleep", lambda s: called.append(s))
        scheduler._sleep_until_time(datetime.now() - timedelta(seconds=1))
        assert called == []

    def test_stop_wakes_sleep(self, scheduler):
        t = threading.Thread(target=lambda: scheduler._sleep(10))
        start = time.monotonic()
        t.start()
        scheduler.stop()
        t.join(timeout=2)
        assert not t.is_alive()
        assert time.monotonic() - start < 2


class TestWaitForGameStart:
    def test_returns_when_live(self, scheduler):
        scheduler.scorekeeper = MagicMock(consecutive_errors=0)
        scheduler.scorekeeper.my_game.scheduled_timestamp = time.time()
        scheduler.scorekeeper.is_in_play.side_effect = [False, True]
        scheduler.scorekeeper.has_ended = False
        assert scheduler._wait_for_game_start() is True

    def test_bails_out_when_game_ended(self, scheduler):
        scheduler.scorekeeper = MagicMock(consecutive_errors=0)
        scheduler.scorekeeper.my_game.scheduled_timestamp = time.time()
        scheduler.scorekeeper.is_in_play.return_value = False
        scheduler.scorekeeper.has_ended = True
        assert scheduler._wait_for_game_start() is False
        assert scheduler.scorekeeper.is_in_play.call_count == 1

    def test_gives_up_when_start_is_long_overdue(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: clock.advance(60))
        scheduler.scorekeeper = MagicMock(consecutive_errors=0)
        start = clock.wall
        scheduler.scorekeeper.my_game.scheduled_timestamp = start
        scheduler.scorekeeper.is_in_play.return_value = False
        scheduler.scorekeeper.has_ended = False
        assert scheduler._wait_for_game_start() is False
        waited_minutes = (clock.wall - start) / 60
        assert scheduler.MAX_WAIT_FOR_START_MINUTES < waited_minutes <= scheduler.MAX_WAIT_FOR_START_MINUTES + 2

    def test_keeps_waiting_through_a_delayed_start(self, scheduler, monkeypatch):
        # 90 minutes late (weather, a long earlier game): still our game.
        clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: clock.advance(60))
        scheduler.scorekeeper = MagicMock(consecutive_errors=0)
        scheduler.scorekeeper.my_game.scheduled_timestamp = clock.wall
        scheduler.scorekeeper.is_in_play.side_effect = [False] * 90 + [True]
        scheduler.scorekeeper.has_ended = False
        assert scheduler._wait_for_game_start() is True


class TestPreGameChecks:
    """Around the scheduled start the checks are fast, so the opening seconds of the clock are seen."""

    @pytest.fixture
    def waiting(self, scheduler, monkeypatch):
        scheduler.config.check_interval = 2.0
        scheduler.config.pre_game_check_interval = 30.0
        self.clock = FakeClock(scheduler, monkeypatch)
        self.sleeps = []

        def fake_sleep(seconds):
            self.sleeps.append((self.clock.wall - self.start, seconds))
            self.clock.advance(seconds)

        monkeypatch.setattr(scheduler, "_sleep", fake_sleep)
        self.start = self.clock.wall + 300  # woken 5 minutes before the game
        keeper = MagicMock(consecutive_errors=0, has_ended=False)
        keeper.my_game.scheduled_timestamp = self.start
        keeper.is_in_play.return_value = False
        scheduler.scorekeeper = keeper
        return scheduler

    def test_slow_before_the_scheduled_start_fast_after_it(self, waiting):
        waiting._wait_for_game_start()  # gives up after MAX_WAIT_FOR_START_MINUTES
        before = {s for at, s in self.sleeps if at < 0}
        opening = {s for at, s in self.sleeps if 0 <= at <= 30 * 60 - 2}
        late = {s for at, s in self.sleeps if at > 30 * 60 + 30}
        assert before == {30.0}
        assert opening == {2.0}
        assert late == {30.0}

    def test_fast_checks_back_off_while_the_api_is_failing(self, waiting):
        self.clock.advance(300)
        waiting.scorekeeper.consecutive_errors = 3
        waiting.scorekeeper.is_in_play.side_effect = [False, True]
        assert waiting._wait_for_game_start() is True
        assert self.sleeps[0][1] == 16.0


class TestGoalTiming:
    """The lights are aimed at the moment the goal shows on the TV, 3 s late."""

    @pytest.fixture
    def live(self, scheduler, monkeypatch):
        self.clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: self.clock.advance(s))
        monkeypatch.setattr(scheduler, "_ensure_esp32_ready", lambda: True)
        self.timers = []
        test = self

        class FakeTimer:
            daemon = False

            def __init__(self, delay, fn, args=()):
                test.timers.append(delay)

            def start(self): pass
            def cancel(self): pass
            def is_alive(self): return False
            def join(self, timeout=None): pass

        monkeypatch.setattr(sched_mod.threading, "Timer", FakeTimer)
        keeper = MagicMock(consecutive_errors=0, last_score=0, last_goal_time=None)
        keeper.my_game = game_at(self.clock.wall)
        keeper.check_for_goal.side_effect = [(True, True), (False, False)]
        scheduler.scorekeeper = keeper
        scheduler.game_team = "WSH"
        return scheduler

    def test_goal_placed_on_the_clock(self, live):
        # Scored 27 s before the stick noticed; the TV is 40 s behind the game.
        live.store.get_celebration_delay.return_value = 40
        live.scorekeeper.last_goal_time = self.clock.mono - 27
        live._monitor_live_game()
        assert self.timers == [40 + 3 - 27]

    def test_goal_already_on_the_tv_fires_at_once(self, live):
        live.store.get_celebration_delay.return_value = 20
        live.scorekeeper.last_goal_time = self.clock.mono - 27
        live._monitor_live_game()
        assert self.timers == []
        live.led_controller.celebrate.assert_called_once_with("WSH")

    def test_goal_that_could_not_be_placed(self, live):
        live.store.get_celebration_delay.return_value = 40
        live._monitor_live_game()
        assert self.timers == [40 + 3 - 10]

    def test_no_delay_fires_at_once(self, live):
        live.store.get_celebration_delay.return_value = 0
        live.scorekeeper.last_goal_time = self.clock.mono - 1
        live._monitor_live_game()
        assert self.timers == []
        live.led_controller.celebrate.assert_called_once_with("WSH")


class TestGameClockWiring:
    def test_scorekeeper_shares_the_schedulers_clock(self, scheduler, monkeypatch):
        made = {}

        def fake_keeper(game, **kwargs):
            made.update(kwargs, game=game)
            return MagicMock()

        schedule = MagicMock()
        schedule.my_game_today = game_at(time.time())
        monkeypatch.setattr(sched_mod, "GameSchedule", lambda team: schedule)
        monkeypatch.setattr(sched_mod, "ScoreKeeper", fake_keeper)
        monkeypatch.setattr(scheduler, "_monotonic", lambda: 42.0)
        assert scheduler._setup_today_game() is True
        assert made["game_clock"] is scheduler.game_clock
        assert made["fresh_feed"] is True
        assert made["monotonic"]() == 42.0


def game_at(ts, away="TOR", home="WSH"):
    game = MagicMock()
    game.scheduled_timestamp = ts
    game.away_team = away
    game.home_team = home
    return game


class TestSetupTodayGame:
    def test_fetch_failure_is_not_reported_as_no_game(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod.time, "sleep", lambda s: None)
        monkeypatch.setattr(sched_mod, "GameSchedule", MagicMock(side_effect=RuntimeError("DNS")))
        with pytest.raises(ScheduleUnavailable):
            scheduler._setup_today_game()

    def test_empty_schedule_means_no_game(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod, "GameSchedule", MagicMock(side_effect=NoGamesToday("none")))
        assert scheduler._setup_today_game() is False

    def test_unparseable_schedule_is_a_fetch_failure(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod.time, "sleep", lambda s: None)
        monkeypatch.setattr(sched_mod, "GameSchedule", MagicMock(side_effect=ValueError("bad date")))
        with pytest.raises(ScheduleUnavailable):
            scheduler._setup_today_game()

    def test_find_today_game_retries_until_the_schedule_arrives(self, scheduler, monkeypatch):
        outcomes = iter([ScheduleUnavailable("x"), ScheduleUnavailable("x"), True])

        def setup():
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        sleeps = []
        monkeypatch.setattr(scheduler, "_setup_today_game", setup)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: sleeps.append(s))
        assert scheduler._find_today_game() is True
        assert len(sleeps) == 2
        assert sleeps[1] > sleeps[0]  # backs off

    def test_find_today_game_gives_up_when_stopped(self, scheduler, monkeypatch):
        def setup():
            scheduler.running = False
            raise ScheduleUnavailable("x")
        monkeypatch.setattr(scheduler, "_setup_today_game", setup)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: None)
        assert scheduler._find_today_game() is False


class TestTeam:
    def test_cycle_picks_up_team_changed_in_the_app(self, scheduler, monkeypatch):
        seen = []
        monkeypatch.setattr(scheduler, "_run_code_update", lambda: None)
        monkeypatch.setattr(scheduler, "_find_today_game", lambda: seen.append(scheduler.get_team()) or False)
        monkeypatch.setattr(scheduler, "_run_system_update_if_due", lambda: None)
        monkeypatch.setattr(scheduler, "_sleep_until_daily_check", lambda: True)
        scheduler.store.get_team.return_value = "TOR"
        scheduler.run_daily_cycle()
        assert seen == ["TOR"]

    def test_team_given_in_config_is_not_overridden(self, monkeypatch):
        store = MagicMock()
        store.get_team.return_value = "WSH"
        monkeypatch.setattr(sched_mod, "ConfigStore", lambda: store)
        monkeypatch.setattr(sched_mod, "LEDController", lambda **kw: MagicMock())
        monkeypatch.setattr(sched_mod, "ESP32Reset", lambda **kw: MagicMock())
        s = StickCheckScheduler(SchedulerConfig(team_abbr="BOS"))
        s._refresh_team()
        assert s.get_team() == "BOS"

    def test_team_change_restarts_the_cycle(self, scheduler):
        scheduler.store.get_team.return_value = "TOR"
        scheduler.notify_config_changed()
        assert scheduler.cycle_restart_requested()

    def test_delay_only_change_does_not_restart_the_cycle(self, scheduler):
        scheduler.notify_config_changed()
        assert not scheduler.cycle_restart_requested()

    def test_cycle_restart_wakes_a_sleeping_scheduler(self, scheduler):
        t = threading.Thread(target=lambda: scheduler._sleep(10))
        t.start()
        scheduler.request_cycle_restart()
        t.join(timeout=2)
        assert not t.is_alive()


class TestMonitorLiveGame:
    @pytest.fixture
    def live(self, scheduler, monkeypatch):
        self.clock = FakeClock(scheduler, monkeypatch)
        self.sleeps = []

        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.advance(seconds)

        monkeypatch.setattr(scheduler, "_sleep", fake_sleep)
        monkeypatch.setattr(scheduler, "_ensure_esp32_ready", lambda: True)
        keeper = MagicMock()
        keeper.my_game = game_at(self.clock.wall)
        keeper.consecutive_errors = 0
        keeper.last_score = 0
        keeper.last_goal_time = None
        scheduler.scorekeeper = keeper
        scheduler.game_team = "WSH"
        return scheduler

    def test_celebrates_a_goal(self, live):
        live.scorekeeper.check_for_goal.side_effect = [(True, True), (False, False)]
        live._monitor_live_game()
        live.led_controller.celebrate.assert_called_once_with("WSH")

    def test_backs_off_while_the_api_is_failing(self, live):
        results = [(False, True)] * 5 + [(False, False)]
        errors = iter([1, 2, 3, 4, 5, 0])

        def check():
            live.scorekeeper.consecutive_errors = next(errors)
            return results.pop(0)

        live.scorekeeper.check_for_goal.side_effect = check
        live._monitor_live_game()
        waits = self.sleeps[:5]
        assert waits == sorted(waits) and waits[0] > live.config.check_interval
        assert max(waits) <= sched_mod.MAX_POLL_BACKOFF_SECONDS

    def test_stops_when_the_game_never_reports_final(self, live):
        live.scorekeeper.check_for_goal.return_value = (False, True)
        live.scorekeeper.consecutive_errors = 3
        live._monitor_live_game()  # must return
        assert self.clock.wall >= live.scorekeeper.my_game.scheduled_timestamp + sched_mod.MAX_GAME_HOURS * 3600

    def test_celebration_delay_does_not_block_polling(self, live, monkeypatch):
        live.store.get_celebration_delay.return_value = 30
        timers = []

        class FakeTimer:
            daemon = False

            def __init__(self, delay, fn, args=()):
                timers.append((delay, fn, args))

            def start(self): pass
            def cancel(self): pass
            def is_alive(self): return False
            def join(self, timeout=None): pass

        monkeypatch.setattr(sched_mod.threading, "Timer", FakeTimer)
        live.scorekeeper.check_for_goal.side_effect = [(True, True), (False, False)]
        live._monitor_live_game()
        assert timers[0][0] == 30 + 3 - 10  # goal not placed: the feed's shortest lag is assumed
        assert timers[0][0] not in self.sleeps
        live.led_controller.celebrate.assert_not_called()  # the timer does it

    def test_final_goal_celebration_is_not_cut_short(self, live):
        # Overtime winner: the game is final on the very next poll. The strip
        # must be left alone long enough for the celebration to play.
        order = []
        live.led_controller.celebrate.side_effect = lambda team: order.append(("celebrate", self.clock.mono))
        live.led_controller.idle.side_effect = lambda: order.append(("idle", self.clock.mono))
        live.scorekeeper.check_for_goal.side_effect = [(True, True), (False, False)]
        live._monitor_live_game()
        assert [name for name, _ in order] == ["celebrate", "idle"]
        assert order[1][1] - order[0][1] >= sched_mod.CELEBRATION_SECONDS

    def test_uses_the_team_the_schedule_was_built_for(self, live):
        live.game_team = "TOR"
        live.scorekeeper.check_for_goal.side_effect = [(True, True), (False, False)]
        live._monitor_live_game()
        live.led_controller.celebrate.assert_called_once_with("TOR")

    def test_stops_when_the_team_is_changed_mid_game(self, live):
        def check():
            live.request_cycle_restart()
            return (False, True)
        live.scorekeeper.check_for_goal.side_effect = check
        live._monitor_live_game()
        assert live.scorekeeper.check_for_goal.call_count == 1


class TestDailyCycle:
    @pytest.fixture
    def cycle(self, scheduler, monkeypatch):
        self.calls = []
        monkeypatch.setattr(scheduler, "_run_code_update", lambda: self.calls.append("code_update"))
        monkeypatch.setattr(scheduler, "_run_system_update_if_due", lambda: self.calls.append("system_update"))
        monkeypatch.setattr(scheduler, "_sleep_until_daily_check", lambda: self.calls.append("sleep_daily") or True)
        monkeypatch.setattr(scheduler, "_sleep_until_game_start", lambda: self.calls.append("sleep_game") or True)
        monkeypatch.setattr(scheduler, "_wait_for_game_start", lambda: self.calls.append("wait_start") or True)
        monkeypatch.setattr(scheduler, "_monitor_live_game", lambda: self.calls.append("monitor"))
        monkeypatch.setattr(sched_mod.HockeySeasonDetector, "is_hockey_season", staticmethod(lambda date=None: True))
        return scheduler

    def test_game_day(self, cycle, monkeypatch):
        monkeypatch.setattr(cycle, "_find_today_game", lambda: True)
        cycle.run_daily_cycle()
        assert self.calls == ["code_update", "system_update", "sleep_game", "wait_start", "monitor", "sleep_daily"]

    def test_clock_jump_before_the_game_replans_instead_of_monitoring(self, cycle, monkeypatch):
        monkeypatch.setattr(cycle, "_find_today_game", lambda: True)
        monkeypatch.setattr(cycle, "_sleep_until_game_start", lambda: False)
        cycle.run_daily_cycle()
        assert "monitor" not in self.calls and "wait_start" not in self.calls


class TestSystemUpdateTiming:
    @pytest.fixture
    def upd(self, scheduler, monkeypatch):
        self.clock = FakeClock(scheduler, monkeypatch)
        self.ran = []
        monkeypatch.setattr(sched_mod, "system_update_due", lambda now=None: True)
        monkeypatch.setattr(sched_mod, "is_overlay_active", lambda: False)
        monkeypatch.setattr(sched_mod, "run_system_updates", lambda: self.ran.append(1) or True)
        monkeypatch.setattr(sched_mod, "record_system_update", lambda now=None: self.ran.append("recorded"))
        return scheduler

    def test_runs_on_a_day_without_a_game(self, upd):
        upd.game_schedule = None
        upd._run_system_update_if_due()
        assert self.ran == [1, "recorded"]

    def test_does_not_start_close_to_puck_drop(self, upd):
        upd.game_schedule = MagicMock()
        upd.game_schedule.my_game_today = game_at(self.clock.wall + 3600)
        upd._run_system_update_if_due()
        assert self.ran == []

    def test_runs_when_the_game_is_hours_away(self, upd):
        upd.game_schedule = MagicMock()
        upd.game_schedule.my_game_today = game_at(self.clock.wall + 8 * 3600)
        upd._run_system_update_if_due()
        assert self.ran == [1, "recorded"]

    def test_failed_update_is_not_recorded(self, upd, monkeypatch):
        monkeypatch.setattr(sched_mod, "run_system_updates", lambda: False)
        upd.game_schedule = None
        upd._run_system_update_if_due()
        assert self.ran == []

    def test_not_due_does_nothing(self, upd, monkeypatch):
        monkeypatch.setattr(sched_mod, "system_update_due", lambda now=None: False)
        upd.game_schedule = None
        upd._run_system_update_if_due()
        assert self.ran == []


class TestCodeUpdate:
    @pytest.fixture
    def upd(self, scheduler, monkeypatch):
        self.calls = []
        self.available = True
        monkeypatch.setattr(sched_mod, "is_overlay_active", lambda: False)
        monkeypatch.setattr(sched_mod, "overlay_reenable_pending", lambda: False)
        monkeypatch.setattr(sched_mod, "code_check_due", lambda today=None: True)
        monkeypatch.setattr(sched_mod, "record_code_check", lambda today=None: self.calls.append("recorded"))
        monkeypatch.setattr(sched_mod, "updates_available", lambda: self.available)
        monkeypatch.setattr(sched_mod, "update_code", lambda: self.calls.append("update") or True)
        monkeypatch.setattr(sched_mod, "check_esp32_changes", lambda: False)
        monkeypatch.setattr(sched_mod, "apply_install_fixups", lambda: None)
        monkeypatch.setattr(sched_mod.subprocess, "run", lambda cmd, **k: self.calls.append(" ".join(cmd)))
        return scheduler

    def test_installs_and_restarts(self, upd):
        upd._run_code_update()
        assert self.calls == ["recorded", "update", "sudo systemctl restart goalstick"]

    def test_checked_once_a_day(self, upd, monkeypatch):
        monkeypatch.setattr(sched_mod, "code_check_due", lambda today=None: False)
        upd._run_code_update()
        assert self.calls == []

    def test_failed_check_is_retried_next_cycle(self, upd):
        self.available = None
        upd._run_code_update()
        assert self.calls == []  # not recorded, so still due

    def test_overlay_reboots_only_when_it_was_really_disabled(self, upd, monkeypatch):
        monkeypatch.setattr(sched_mod, "is_overlay_active", lambda: True)
        monkeypatch.setattr(sched_mod, "disable_overlay_for_update", lambda: False)
        upd._run_code_update()
        assert not any("reboot" in c for c in self.calls)

    def test_overlay_does_not_retry_when_last_attempt_left_it_active(self, upd, monkeypatch):
        # Marker present and overlay still on: turning it off did not work.
        monkeypatch.setattr(sched_mod, "is_overlay_active", lambda: True)
        monkeypatch.setattr(sched_mod, "overlay_reenable_pending", lambda: True)
        monkeypatch.setattr(sched_mod, "disable_overlay_for_update", lambda: self.calls.append("disable") or True)
        upd._run_code_update()
        assert "disable" not in self.calls
        assert not any("reboot" in c for c in self.calls)

    def test_read_write_boot_updates_then_restores_the_overlay(self, upd, monkeypatch):
        monkeypatch.setattr(sched_mod, "overlay_reenable_pending", lambda: True)
        monkeypatch.setattr(sched_mod, "enable_overlay_after_update", lambda: self.calls.append("enable") or True)
        monkeypatch.setattr(sched_mod, "clear_overlay_reenable", lambda: self.calls.append("clear"))
        upd._run_code_update()
        assert self.calls == ["recorded", "update", "enable", "clear", "sudo reboot"]

    def test_read_write_boot_restores_the_overlay_even_without_an_update(self, upd, monkeypatch):
        self.available = None
        monkeypatch.setattr(sched_mod, "overlay_reenable_pending", lambda: True)
        monkeypatch.setattr(sched_mod, "enable_overlay_after_update", lambda: self.calls.append("enable") or True)
        monkeypatch.setattr(sched_mod, "clear_overlay_reenable", lambda: self.calls.append("clear"))
        upd._run_code_update()
        assert self.calls == ["enable", "clear", "sudo reboot"]


class TestHealth:
    def test_healthy_while_beating(self, scheduler):
        scheduler._beat()
        assert scheduler.is_healthy() is True

    def test_unhealthy_when_the_loop_goes_silent(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        scheduler._beat()
        clock.advance(sched_mod.HEARTBEAT_MAX_SILENCE_SECONDS + 1)
        assert scheduler.is_healthy() is False

    def test_silence_during_maintenance_is_expected(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        scheduler._beat()
        with maintenance.in_maintenance("apt upgrade"):
            clock.advance(3600)
            assert scheduler.is_healthy() is True

    def test_not_running_is_healthy(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        scheduler._beat()
        scheduler.running = False
        clock.advance(3600)
        assert scheduler.is_healthy() is True

    def test_long_sleep_keeps_beating(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod, "HEARTBEAT_SLEEP_CHUNK_SECONDS", 0.01)
        beats = []
        monkeypatch.setattr(scheduler, "_beat", lambda: beats.append(1))
        scheduler._sleep(0.05)
        assert len(beats) >= 4


class TestTimeSync:
    def test_waits_for_the_clock_before_the_first_cycle(self, scheduler, monkeypatch):
        answers = iter([False, False, True])
        monkeypatch.setattr(sched_mod, "time_is_synchronized", lambda: next(answers))
        slept = []
        monkeypatch.setattr(scheduler, "_sleep", lambda s: slept.append(s))
        scheduler.config.time_sync_timeout = 60
        assert scheduler._wait_for_time_sync() is True
        assert len(slept) == 2

    def test_gives_up_after_the_timeout(self, scheduler, monkeypatch):
        clock = FakeClock(scheduler, monkeypatch)
        monkeypatch.setattr(sched_mod, "time_is_synchronized", lambda: False)
        monkeypatch.setattr(scheduler, "_sleep", lambda s: clock.advance(s))
        scheduler.config.time_sync_timeout = 30
        assert scheduler._wait_for_time_sync() is False

    def test_does_not_wait_when_sync_state_is_unknown(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod, "time_is_synchronized", lambda: None)
        slept = []
        monkeypatch.setattr(scheduler, "_sleep", lambda s: slept.append(s))
        scheduler.config.time_sync_timeout = 60
        assert scheduler._wait_for_time_sync() is True
        assert slept == []


class TestRunLoop:
    def test_exception_in_cycle_does_not_stop_scheduler(self, scheduler, monkeypatch):
        monkeypatch.setattr(sched_mod, "ERROR_BACKOFF_SECONDS", 0)
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("NHL API exploded")
            scheduler.running = False

        monkeypatch.setattr(scheduler, "run_daily_cycle", cycle)
        scheduler.start()
        assert len(calls) == 2
        assert scheduler.running is False

    def test_keyboard_interrupt_stops(self, scheduler, monkeypatch):
        def cycle():
            raise KeyboardInterrupt
        monkeypatch.setattr(scheduler, "run_daily_cycle", cycle)
        scheduler.start()
        assert scheduler.running is False


class TestUpdatesOnHold:
    """`sudo touch /etc/goalstick/hold-updates` keeps a device on the code and packages it has."""

    @pytest.fixture
    def held(self, scheduler, monkeypatch, tmp_path):
        self.ran = []
        hold = tmp_path / "hold-updates"
        hold.touch()
        monkeypatch.setattr(auto_update, "UPDATE_HOLD_PATH", hold, raising=False)
        monkeypatch.setattr(sched_mod, "is_overlay_active", lambda: False)
        monkeypatch.setattr(sched_mod, "overlay_reenable_pending", lambda: False)
        monkeypatch.setattr(sched_mod, "system_update_due", lambda now=None: True)
        monkeypatch.setattr(sched_mod, "code_check_due", lambda today=None: True)
        monkeypatch.setattr(sched_mod, "run_system_updates", lambda: self.ran.append("system") or True)
        monkeypatch.setattr(sched_mod, "record_system_update", lambda now=None: None)
        monkeypatch.setattr(sched_mod, "record_code_check", lambda today=None: None)
        monkeypatch.setattr(sched_mod, "updates_available", lambda: self.ran.append("checked") or True)
        monkeypatch.setattr(sched_mod, "update_code", lambda: self.ran.append("code") or True)
        monkeypatch.setattr(sched_mod, "check_esp32_changes", lambda: False)
        monkeypatch.setattr(sched_mod, "apply_install_fixups", lambda: None)
        monkeypatch.setattr(sched_mod.subprocess, "run", lambda cmd, **k: self.ran.append(" ".join(cmd)))
        scheduler.game_schedule = None
        self.hold = hold
        return scheduler

    def test_system_packages_are_left_alone(self, held):
        held._run_system_update_if_due()
        assert self.ran == []

    def test_new_code_is_not_fetched_or_installed(self, held):
        held._run_code_update()
        assert self.ran == []

    def test_updates_resume_when_the_hold_is_removed(self, held):
        self.hold.unlink()
        held._run_system_update_if_due()
        held._run_code_update()
        assert "system" in self.ran and "code" in self.ran
