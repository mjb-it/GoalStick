import sys
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

import StickCheck.scorekeeper as sk_mod
from StickCheck.scorekeeper import Game, GameSchedule, NoGamesToday, ScoreKeeper


def make_game(state="FUT", schedule_state="OK", home="WSH", away="TOR"):
    return Game({
        "id": 2025020001,
        "gameState": state,
        "gameScheduleState": schedule_state,
        "awayTeam": {"abbrev": away},
        "homeTeam": {"abbrev": home},
        "startTimeUTC": "2026-01-15T00:00:00Z",
    })


@pytest.fixture
def keeper():
    game = make_game(state="LIVE")
    game.my_team_location = "homeTeam"
    sk = ScoreKeeper(game)
    sk._client = MagicMock()
    return sk


def pbp(state="LIVE", schedule_state="OK", score=0):
    return {"gameState": state, "gameScheduleState": schedule_state,
            "homeTeam": {"score": score}, "awayTeam": {"score": 0}}


class TestGame:
    def test_abandoned_flags(self):
        assert make_game(schedule_state="PPD").is_abandoned
        assert make_game(schedule_state="CNCL").is_abandoned
        assert make_game(schedule_state="SUSP").is_abandoned
        assert not make_game(schedule_state="OK").is_abandoned

    def test_missing_schedule_state_defaults_ok(self):
        g = Game({
            "id": 1, "gameState": "FUT",
            "awayTeam": {"abbrev": "A"}, "homeTeam": {"abbrev": "B"},
            "startTimeUTC": "2026-01-15T00:00:00Z",
        })
        assert g.schedule_state == "OK"

    def test_is_live_for_crit(self):
        assert make_game(state="CRIT").is_live


class TestGameSchedule:
    def test_skips_postponed_game(self):
        sched = GameSchedule.__new__(GameSchedule)
        sched.my_game_today = None
        sched._my_team = "WSH"
        games = {"games": [
            {"id": 1, "gameState": "FUT", "gameScheduleState": "PPD",
             "awayTeam": {"abbrev": "TOR"}, "homeTeam": {"abbrev": "WSH"},
             "startTimeUTC": "2026-01-15T00:00:00Z"},
        ]}
        sched._set_schedule(games)
        assert sched.my_game_today is None

    def test_finds_game(self):
        sched = GameSchedule.__new__(GameSchedule)
        sched.my_game_today = None
        sched._my_team = "WSH"
        games = {"games": [
            {"id": 1, "gameState": "FUT", "gameScheduleState": "OK",
             "awayTeam": {"abbrev": "WSH"}, "homeTeam": {"abbrev": "TOR"},
             "startTimeUTC": "2026-01-15T00:00:00Z"},
        ]}
        sched._set_schedule(games)
        assert sched.my_game_today.game_id == 1
        assert sched.my_game_today.my_team_location == "awayTeam"


class TestEmptySchedule:
    def test_no_games_raises_no_games_today(self):
        sched = GameSchedule.__new__(GameSchedule)
        sched.my_game_today = None
        sched._my_team = "WSH"
        with pytest.raises(NoGamesToday):
            sched._set_schedule({"games": []})


class TestScoreKeeper:
    def test_over_state_ends_game(self, keeper):
        # "OVER" is what the API reports between the final horn and FINAL.
        keeper._client.game_center.play_by_play.return_value = pbp(state="OVER")
        assert keeper.check_for_goal() == (False, False)
        assert keeper.has_ended

    def test_unknown_state_mid_game_keeps_monitoring(self, keeper):
        keeper._client.game_center.play_by_play.return_value = pbp(state="PRE")
        assert keeper.check_for_goal() == (False, True)
        assert not keeper.has_ended

    def test_goal_detected(self, keeper):
        keeper._client.game_center.play_by_play.return_value = pbp(score=0)
        assert keeper.check_for_goal() == (False, True)
        keeper._client.game_center.play_by_play.return_value = pbp(score=1)
        assert keeper.check_for_goal() == (True, True)
        keeper._client.game_center.play_by_play.return_value = pbp(score=1)
        assert keeper.check_for_goal() == (False, True)

    def test_first_poll_mid_game_is_baseline_not_a_goal(self, keeper):
        # Service (re)started with the game already 3-1: nothing was just scored.
        keeper._client.game_center.play_by_play.return_value = pbp(score=3)
        assert keeper.check_for_goal() == (False, True)
        assert keeper.last_score == 3
        keeper._client.game_center.play_by_play.return_value = pbp(score=4)
        assert keeper.check_for_goal() == (True, True)

    def test_goal_in_the_opening_seconds_counts_when_watched_from_before_puck_drop(self, keeper):
        # We saw the game not yet started, so 0-0 is known: a goal scored
        # before the first score poll is a real one.
        keeper._client.game_center.play_by_play.return_value = {"gameState": "PRE"}
        assert keeper.is_in_play() is False
        keeper._client.game_center.play_by_play.return_value = pbp(score=1)
        assert keeper.check_for_goal() == (True, True)

    def test_failed_pregame_check_does_not_prove_the_score_was_zero(self, keeper):
        keeper._client.game_center.play_by_play.side_effect = RuntimeError("503")
        assert keeper.is_in_play() is False
        keeper._client.game_center.play_by_play.side_effect = None
        keeper._client.game_center.play_by_play.return_value = pbp(score=2)
        assert keeper.check_for_goal() == (False, True)
        assert keeper.last_score == 2

    def test_baseline_waits_for_first_successful_poll(self, keeper):
        keeper._client.game_center.play_by_play.side_effect = RuntimeError("503")
        assert keeper.check_for_goal() == (False, True)
        keeper._client.game_center.play_by_play.side_effect = None
        keeper._client.game_center.play_by_play.return_value = pbp(score=2)
        assert keeper.check_for_goal() == (False, True)
        assert keeper.last_score == 2

    def test_consecutive_errors_counted_and_reset(self, keeper):
        keeper._client.game_center.play_by_play.side_effect = RuntimeError("503")
        keeper.check_for_goal()
        keeper.check_for_goal()
        assert keeper.consecutive_errors == 2
        keeper._client.game_center.play_by_play.side_effect = None
        keeper._client.game_center.play_by_play.return_value = pbp(score=0)
        keeper.check_for_goal()
        assert keeper.consecutive_errors == 0

    def test_malformed_payload_counts_as_error(self, keeper):
        keeper._client.game_center.play_by_play.return_value = {"gameState": "LIVE"}
        assert keeper.check_for_goal() == (False, True)
        assert keeper.consecutive_errors == 1

    @pytest.mark.parametrize("state", ["FINAL", "OFF"])
    def test_final_ends_game(self, keeper, state):
        keeper._client.game_center.play_by_play.return_value = pbp(state=state)
        assert keeper.check_for_goal() == (False, False)
        assert keeper.has_ended
        # Cached: no further API calls
        keeper._client.game_center.play_by_play.reset_mock()
        assert keeper.check_for_goal() == (False, False)
        keeper._client.game_center.play_by_play.assert_not_called()

    @pytest.mark.parametrize("sched", ["PPD", "SUSP", "CNCL"])
    def test_postponed_ends_game(self, keeper, sched):
        keeper._client.game_center.play_by_play.return_value = pbp(state="FUT", schedule_state=sched)
        assert keeper.check_for_goal() == (False, False)
        assert keeper.has_ended

    def test_is_in_play_marks_postponed_as_ended(self, keeper):
        keeper._client.game_center.play_by_play.return_value = {"gameState": "FUT", "gameScheduleState": "PPD"}
        assert keeper.is_in_play() is False
        assert keeper.has_ended

    def test_is_in_play_not_started_not_ended(self, keeper):
        keeper._client.game_center.play_by_play.return_value = {"gameState": "PRE", "gameScheduleState": "OK"}
        assert keeper.is_in_play() is False
        assert not keeper.has_ended

    def test_is_in_play_live(self, keeper):
        keeper._client.game_center.play_by_play.return_value = {"gameState": "LIVE"}
        assert keeper.is_in_play() is True

    def test_api_error_assumes_still_in_play(self, keeper):
        keeper._client.game_center.play_by_play.side_effect = RuntimeError("503")
        assert keeper.check_for_goal() == (False, True)
        assert not keeper.has_ended

    def test_score_correction(self, keeper):
        keeper.last_score = 2
        keeper._client.game_center.play_by_play.return_value = pbp(score=1)
        assert keeper.check_for_goal() == (False, True)
        assert keeper.last_score == 1


class TestGameClockFeed:
    """Every payload goes to the game clock, which says when each goal was really scored."""

    @pytest.fixture
    def timed(self):
        game = make_game(state="LIVE")
        game.my_team_location = "homeTeam"
        clock = MagicMock()
        self.now = 500.0
        sk = ScoreKeeper(game, game_clock=clock, monotonic=lambda: self.now)
        sk._client = MagicMock()
        return sk

    def test_a_new_game_starts_with_a_clean_clock(self, timed):
        timed.game_clock.reset.assert_called_once_with()

    def test_every_payload_is_observed(self, timed):
        first, second = pbp(state="PRE"), pbp(score=0)
        timed._client.game_center.play_by_play.return_value = first
        timed.is_in_play()
        self.now = 502.0
        timed._client.game_center.play_by_play.return_value = second
        timed.check_for_goal()
        calls = timed.game_clock.observe.call_args_list
        assert [(c.args[0], c.args[1]) for c in calls] == [(first, 500.0), (second, 502.0)]

    def test_goal_time_comes_from_the_clock(self, timed):
        timed._client.game_center.play_by_play.return_value = pbp(score=0)
        timed.check_for_goal()
        assert timed.last_goal_time is None
        scored = pbp(score=1)
        timed._client.game_center.play_by_play.return_value = scored
        timed.game_clock.goal_time.return_value = 471.0
        self.now = 504.0
        assert timed.check_for_goal() == (True, True)
        timed.game_clock.goal_time.assert_called_once_with(scored, "homeTeam", 504.0)
        assert timed.last_goal_time == 471.0

    def test_goal_that_cannot_be_placed(self, timed):
        timed._client.game_center.play_by_play.return_value = pbp(score=0)
        timed.check_for_goal()
        timed._client.game_center.play_by_play.return_value = pbp(score=1)
        timed.game_clock.goal_time.return_value = None
        assert timed.check_for_goal() == (True, True)
        assert timed.last_goal_time is None

    def test_a_failing_clock_never_loses_a_goal(self, timed):
        timed.game_clock.observe.side_effect = RuntimeError("bug")
        timed.game_clock.goal_time.side_effect = RuntimeError("bug")
        timed._client.game_center.play_by_play.return_value = pbp(score=0)
        timed.check_for_goal()
        timed._client.game_center.play_by_play.return_value = pbp(score=1)
        assert timed.check_for_goal() == (True, True)
        assert timed.last_goal_time is None

    def test_works_without_a_clock(self, keeper):
        keeper._client.game_center.play_by_play.return_value = pbp(score=0)
        keeper.check_for_goal()
        keeper._client.game_center.play_by_play.return_value = pbp(score=1)
        assert keeper.check_for_goal() == (True, True)
        assert keeper.last_goal_time is None


class TestPregameErrors:
    def test_failed_pregame_checks_are_counted_for_the_backoff(self, keeper):
        keeper._client.game_center.play_by_play.side_effect = RuntimeError("503")
        keeper.is_in_play()
        keeper.is_in_play()
        assert keeper.consecutive_errors == 2
        keeper._client.game_center.play_by_play.side_effect = None
        keeper._client.game_center.play_by_play.return_value = pbp(state="PRE")
        keeper.is_in_play()
        assert keeper.consecutive_errors == 0


class TestFreshFeed:
    """The CDN holds each copy of the feed for up to 20 s; a fresh fetch skips it."""

    @pytest.fixture
    def fresh(self, monkeypatch):
        game = make_game(state="LIVE")
        game.my_team_location = "homeTeam"
        sk = ScoreKeeper(game, fresh_feed=True)
        sk._client = MagicMock()
        sk._client.game_center.play_by_play.return_value = pbp(score=0)
        self.fetched = []
        self.fail = False

        def fetch(game_id, http=None):
            self.fetched.append(game_id)
            if self.fail:
                raise RuntimeError("403")
            return pbp(score=0)

        monkeypatch.setattr(sk_mod, "fetch_uncached_play_by_play", fetch)
        return sk

    def test_fresh_fetch_is_used(self, fresh):
        assert fresh.check_for_goal() == (False, True)
        assert self.fetched == [2025020001]
        fresh._client.game_center.play_by_play.assert_not_called()

    def test_not_used_unless_asked_for(self, keeper, monkeypatch):
        monkeypatch.setattr(sk_mod, "fetch_uncached_play_by_play", MagicMock(side_effect=AssertionError))
        keeper._client.game_center.play_by_play.return_value = pbp(score=0)
        assert keeper.check_for_goal() == (False, True)

    def test_a_failed_fresh_fetch_falls_back_for_that_check(self, fresh):
        self.fail = True
        assert fresh.check_for_goal() == (False, True)
        assert fresh.consecutive_errors == 0
        fresh._client.game_center.play_by_play.assert_called_once()
        self.fail = False
        fresh.check_for_goal()
        assert len(self.fetched) == 2
        fresh._client.game_center.play_by_play.assert_called_once()

    def test_gives_up_on_fresh_fetches_after_five_failures_in_a_row(self, fresh):
        self.fail = True
        for _ in range(8):
            fresh.check_for_goal()
        assert len(self.fetched) == sk_mod.MAX_FRESH_FETCH_FAILURES == 5
        assert fresh._client.game_center.play_by_play.call_count == 8

    def test_an_outage_does_not_use_up_the_fresh_attempts(self, fresh):
        # WiFi down for a minute: the cached fetch fails as well, which says
        # nothing about the fresh feed. It must still be tried afterwards.
        self.fail = True
        fresh._client.game_center.play_by_play.side_effect = RuntimeError("no network")
        for _ in range(8):
            fresh.check_for_goal()
        assert fresh.consecutive_errors == 8
        self.fail = False
        fresh._client.game_center.play_by_play.side_effect = None
        before = len(self.fetched)
        assert fresh.check_for_goal() == (False, True)
        assert len(self.fetched) == before + 1
        assert fresh._client.game_center.play_by_play.call_count == 8

    def test_a_success_in_between_resets_the_count(self, fresh):
        for fail in [True] * 4 + [False] + [True] * 4 + [False]:
            self.fail = fail
            fresh.check_for_goal()
        assert len(self.fetched) == 10


class TestFetchUncached:
    def test_asks_with_a_different_address_every_time(self):
        http = MagicMock()
        http.get.return_value.json.return_value = {"gameState": "LIVE"}
        assert sk_mod.fetch_uncached_play_by_play(2025020001, http=http) == {"gameState": "LIVE"}
        sk_mod.fetch_uncached_play_by_play(2025020001, http=http)
        (url1,), kw1 = http.get.call_args_list[0]
        (url2,), kw2 = http.get.call_args_list[1]
        assert url1 == url2 == "https://api-web.nhle.com/v1/gamecenter/2025020001/play-by-play"
        assert kw1["params"] != kw2["params"]
        http.get.return_value.raise_for_status.assert_called()

    def test_an_answer_without_a_game_state_is_an_error(self):
        # Otherwise it would read as "not live" on every check, the cached
        # feed would never be tried, and goals would be missed.
        http = MagicMock()
        http.get.return_value.json.return_value = {"message": "blocked"}
        with pytest.raises(ValueError):
            sk_mod.fetch_uncached_play_by_play(1, http=http)

    def test_an_answer_that_is_not_a_payload_is_an_error(self):
        http = MagicMock()
        http.get.return_value.json.return_value = ["nope"]
        with pytest.raises(ValueError):
            sk_mod.fetch_uncached_play_by_play(1, http=http)
