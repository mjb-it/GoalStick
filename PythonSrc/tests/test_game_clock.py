import sys
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

from StickCheck.game_clock import (
    AIM_LATE_SECONDS, MAX_EVENT_AGE_SECONDS, MIN_FEED_LAG_SECONDS,
    GameClock, celebration_wait,
)

HOME_ID, AWAY_ID = 15, 10


def mmss(seconds):
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def play(kind, remaining, period=1, ptype="REG", **details):
    p = {"typeDescKey": kind, "timeRemaining": mmss(remaining),
         "periodDescriptor": {"number": period, "periodType": ptype}}
    if details:
        p["details"] = details
    return p


def start(period=1, remaining=1200):
    return play("period-start", remaining, period)


def faceoff(remaining, period=1):
    return play("faceoff", remaining, period)


def goal(remaining, home, away, team=HOME_ID, period=1, ptype="REG"):
    return play("goal", remaining, period, ptype, eventOwnerTeamId=team, homeScore=home, awayScore=away)


def pbp(remaining, running, plays=(), period=1, ptype="REG", state="LIVE",
        intermission=False, home=0, away=0):
    return {
        "gameState": state,
        "periodDescriptor": {"number": period, "periodType": ptype},
        "clock": {"secondsRemaining": remaining, "timeRemaining": mmss(remaining),
                  "running": running, "inIntermission": intermission},
        "homeTeam": {"id": HOME_ID, "score": home},
        "awayTeam": {"id": AWAY_ID, "score": away},
        "plays": list(plays),
    }


OPENING = [start(), faceoff(1200)]


@pytest.fixture
def clock():
    return GameClock()


class TestGoalTime:
    def test_a_reading_places_the_goal(self, clock):
        # At t=100 the clock had 19:55 left and was running; the goal came
        # with 19:46 left, so 9 s later, whenever the feed got round to it.
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0)], home=1)
        clock.observe(scored, now=131.0)
        assert clock.goal_time(scored, "homeTeam", now=131.0) == 109.0

    def test_the_earliest_reading_wins(self, clock):
        # A stale copy of the feed makes a reading late, never early.
        clock.observe(pbp(1195, True, OPENING), now=112.0)   # 12 s stale
        clock.observe(pbp(1190, True, OPENING), now=105.0)
        scored = pbp(1180, False, OPENING + [goal(1180, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=140.0) == 115.0

    def test_the_same_copy_seen_again_is_not_a_new_reading(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        clock.observe(pbp(1195, True, OPENING), now=102.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=131.0) == 109.0

    def test_a_reading_from_before_a_stoppage_is_not_used(self, clock):
        # Whistle at 19:30, a minute's break, faceoff, goal at 19:20. The
        # reading from before the whistle would place the goal a minute early.
        plays = OPENING + [play("stoppage", 1170), faceoff(1170)]
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1160, False, plays + [goal(1160, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=230.0) is None

    def test_a_stoppage_the_plays_do_not_show_yet_still_splits_the_readings(self, clock):
        # The stopped clock was seen, but the second faceoff is not in the plays.
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        clock.observe(pbp(1170, False, OPENING), now=130.0)
        clock.observe(pbp(1165, True, OPENING), now=200.0)
        scored = pbp(1160, False, OPENING + [goal(1160, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=230.0) == 205.0

    def test_a_reading_just_before_a_whistle_is_not_taken_for_the_next_run(self, clock):
        # Seen in a real game: the clock read 0:34 running, then stopped at
        # 0:34, but the stoppage and faceoff plays say 0:35. By the plays
        # alone the 0:34 reading belongs to the run after the faceoff. Our
        # goal at 0:26 came before the new run gave a reading of its own.
        plays = OPENING + [play("stoppage", 35, period=3), faceoff(35, period=3)]
        clock.observe(pbp(34, True, plays[:2], period=3), now=88.0)
        clock.observe(pbp(34, False, plays, period=3), now=104.0)     # 40 s break
        scored = pbp(26, False, plays + [goal(26, 1, 0, period=3)], period=3, home=1)
        assert clock.goal_time(scored, "homeTeam", now=160.0) is None

    def test_a_stop_was_seen_but_neither_the_faceoff_nor_the_goal_play_has_arrived(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        clock.observe(pbp(1170, False, OPENING), now=130.0)           # whistle
        scored = pbp(1160, False, OPENING, home=1)                    # play resumed unseen, goal
        assert clock.goal_time(scored, "homeTeam", now=180.0) is None

    def test_the_goals_own_stopped_clock_does_not_cut_it_off(self, clock):
        # The clock stops at the goal, and may read a second off its play.
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        clock.observe(pbp(1187, False, OPENING, home=1), now=125.0)
        scored = pbp(1187, False, OPENING + [goal(1186, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=131.0) == 109.0

    def test_the_faceoff_after_the_goal_does_not_cut_it_off(self, clock):
        # The faceoff that follows a goal has the goal's own time.
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0), faceoff(1186)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=150.0) == 109.0

    def test_without_the_goal_play_the_stopped_clock_is_used(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING, home=1)
        assert clock.goal_time(scored, "homeTeam", now=131.0) == 109.0

    def test_an_older_goal_is_not_mistaken_for_the_new_one(self, clock):
        # Score is 2 but only the first goal's play has arrived.
        plays = OPENING + [goal(1186, 1, 0), faceoff(1186)]
        clock.observe(pbp(1150, True, plays, home=1), now=200.0)
        scored = pbp(1140, False, plays, home=2)
        assert clock.goal_time(scored, "homeTeam", now=240.0) == 210.0

    def test_the_other_teams_goal_is_not_used(self, clock):
        plays = OPENING + [goal(1186, 0, 1, team=AWAY_ID), faceoff(1186)]
        clock.observe(pbp(1150, True, plays, away=1), now=200.0)
        scored = pbp(1140, True, plays, home=1, away=1)  # clock running: nothing to go on
        assert clock.goal_time(scored, "homeTeam", now=240.0) is None

    def test_away_team(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 0, 1, team=AWAY_ID)], away=1)
        assert clock.goal_time(scored, "awayTeam", now=131.0) == 109.0

    def test_no_reading_in_that_run_of_the_clock(self, clock):
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0)], home=1)
        clock.observe(scored, now=131.0)
        assert clock.goal_time(scored, "homeTeam", now=131.0) is None

    def test_readings_from_another_period_are_not_used(self, clock):
        clock.observe(pbp(1195, True, OPENING, period=1), now=100.0)
        plays = OPENING + [start(2), faceoff(1200, period=2), goal(1186, 1, 0, period=2)]
        scored = pbp(1186, False, plays, period=2, home=1)
        assert clock.goal_time(scored, "homeTeam", now=3000.0) is None

    def test_shootout_goal(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(0, False, OPENING + [goal(0, 1, 0, period=5, ptype="SO")],
                     period=5, ptype="SO", home=1)
        assert clock.goal_time(scored, "homeTeam", now=131.0) is None

    def test_how_old_an_estimate_may_be(self):
        # Long enough for the slowest feed the recordings showed (45 s) and
        # a few failed checks; short enough to catch a goal placed on the
        # wrong run of the clock.
        assert MAX_EVENT_AGE_SECONDS == 75

    def test_an_estimate_too_old_to_believe(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=109.0 + MAX_EVENT_AGE_SECONDS + 1) is None

    def test_an_estimate_in_the_future(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=100.0)
        scored = pbp(1186, False, OPENING + [goal(1186, 1, 0)], home=1)
        assert clock.goal_time(scored, "homeTeam", now=105.0) is None

    @pytest.mark.parametrize("payload", [
        {}, {"gameState": "LIVE"}, {"gameState": "LIVE", "clock": None, "plays": None},
        {"gameState": "LIVE", "clock": {"running": True}, "periodDescriptor": {}, "plays": [{}, None, 3]},
        {"gameState": "LIVE", "plays": [{"typeDescKey": "goal", "details": {"eventOwnerTeamId": HOME_ID}}],
         "homeTeam": {"id": HOME_ID, "score": "x"}},
    ])
    def test_odd_payloads_do_not_raise(self, clock, payload):
        clock.observe(payload, now=1.0)
        assert clock.goal_time(payload, "homeTeam", now=2.0) is None
        assert clock.period_start() is None


class TestPeriodStart:
    def test_from_the_opening_run(self, clock):
        clock.observe(pbp(1200, False, [start()], state="LIVE"), now=90.0)
        clock.observe(pbp(1195, True, OPENING), now=105.0)
        assert clock.period_start() == 100.0

    def test_nothing_before_the_clock_has_been_seen_running(self, clock):
        clock.observe(pbp(1200, False, [start()], state="PRE"), now=90.0)
        assert clock.period_start() is None

    def test_joined_in_the_middle_of_the_opening_run(self, clock):
        # Service restarted 40 s into the period; no stoppage yet.
        clock.observe(pbp(1160, True, OPENING), now=500.0)
        assert clock.period_start() == 460.0

    def test_not_from_a_later_run(self, clock):
        plays = OPENING + [play("stoppage", 1170), faceoff(1170)]
        clock.observe(pbp(1160, True, plays), now=500.0)
        assert clock.period_start() is None

    def test_not_from_the_run_after_a_whistle_the_plays_do_not_show_yet(self, clock):
        # Whistle 8 s in, before the stick got a reading. The clock is
        # running again but the second faceoff is not in the plays: taking
        # this for the opening run would put the puck drop 40 s late, and a
        # tap would then save a delay 40 s too small.
        clock.observe(pbp(1192, False, OPENING), now=110.0)
        clock.observe(pbp(1190, True, OPENING), now=150.0)
        assert clock.period_start() is None

    def test_readings_after_a_stoppage_do_not_move_it(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=105.0)
        plays = OPENING + [play("stoppage", 1170), faceoff(1170)]
        clock.observe(pbp(1170, False, plays), now=140.0)
        clock.observe(pbp(1160, True, plays), now=150.0)   # would say 90.0
        assert clock.period_start() == 100.0

    def test_latest_period(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=105.0)
        clock.observe(pbp(900, False, OPENING, intermission=True), now=2000.0)
        plays = OPENING + [start(2), faceoff(1200, period=2)]
        clock.observe(pbp(1190, True, plays, period=2), now=3010.0)
        assert clock.period_start() == 3000.0

    def test_overtime(self, clock):
        plays = OPENING + [start(4, 300), faceoff(300, period=4)]
        clock.observe(pbp(290, True, plays, period=4, ptype="OT"), now=9010.0)
        assert clock.period_start() == 9000.0

    def test_needs_the_opening_faceoff_in_the_plays(self, clock):
        clock.observe(pbp(1195, True, [start()]), now=105.0)
        assert clock.period_start() is None

    def test_reset_forgets(self, clock):
        clock.observe(pbp(1195, True, OPENING), now=105.0)
        clock.reset()
        assert clock.period_start() is None


class TestCelebrationWait:
    def test_placed_goal(self):
        assert celebration_wait(now=130.0, goal_at=109.0, tv_delay=40) == 109 + 40 + AIM_LATE_SECONDS - 130

    def test_placed_goal_already_on_tv(self):
        assert celebration_wait(now=130.0, goal_at=109.0, tv_delay=10) == 0

    def test_goal_that_could_not_be_placed(self):
        # Nothing says how old it is, so assume the least the feed ever
        # takes: that can only make the lights late.
        assert MIN_FEED_LAG_SECONDS == 10
        assert celebration_wait(now=130.0, goal_at=None, tv_delay=40) == 40 + AIM_LATE_SECONDS - 10
        assert celebration_wait(now=130.0, goal_at=None, tv_delay=5) == 0

    def test_no_delay_fires_at_once(self):
        assert celebration_wait(now=130.0, goal_at=129.0, tv_delay=0) == 0
        assert celebration_wait(now=130.0, goal_at=None, tv_delay=0) == 0
