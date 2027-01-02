"""
Works out when things in a game really happened.

The play-by-play feed reaches the stick late, by a different amount every
time: the NHL rebuilds it about every 15 s, and its CDN holds each copy for
up to 20 s more. Timing a celebration from the moment the stick notices a
new score is therefore off by anything from 10 to 45 s.

The feed does carry the game clock, and every play says how much time was
left in the period when it happened. While the clock is running, each new
copy of the feed is a reading: "at this moment there were R seconds left".
A goal scored later in the same run of the clock, with G seconds left,
happened R - G seconds after that reading, however late the feed reports it.

A reading is kept as its "zero": the moment the period clock would reach
0:00 if it never stopped. Every reading from one unbroken run of the clock
has the same zero, except that a stale copy of the feed gives a later one.
So the earliest zero in a run is the best.

All times are time.monotonic() values.
"""

import threading
from collections import deque, namedtuple
from typing import Dict, List, Optional

LIVE_STATES = ("LIVE", "CRIT")

# Aim the lights this long after the goal shows on the TV. The estimate is
# off by a few seconds either way; early spoils the goal, late does not.
AIM_LATE_SECONDS = 3.0
# The least the feed takes to show a goal. A goal that cannot be placed on
# the clock is assumed to be this old and no older: it usually is older
# (20-30 s), which makes the lights late, never early.
MIN_FEED_LAG_SECONDS = 10.0
# An estimate that puts an event further back than this is not believed.
# The slowest feed recorded took 45 s; a goal placed on the wrong run of
# the clock is usually further out than this.
MAX_EVENT_AGE_SECONDS = 75.0

_MAX_READINGS = 256

_Reading = namedtuple("_Reading", "period remaining zero run")


def _seconds(text) -> Optional[int]:
    """'MM:SS' as seconds."""
    try:
        minutes, seconds = str(text).split(":")
        return int(minutes) * 60 + int(seconds)
    except (ValueError, AttributeError):
        return None


def _period_of(item) -> Optional[int]:
    """Period number of a payload or a play; None in a shootout (it has no clock)."""
    descriptor = item.get("periodDescriptor")
    if not isinstance(descriptor, dict) or descriptor.get("periodType") == "SO":
        return None
    number = descriptor.get("number")
    return number if isinstance(number, int) and not isinstance(number, bool) else None


def _plays(pbp: dict) -> Optional[list]:
    plays = pbp.get("plays")
    if not isinstance(plays, list):
        return None
    return [p for p in plays if isinstance(p, dict)]


class GameClock:
    """
    Collects clock readings from play-by-play payloads and places goals and
    period starts on them. Safe to use from several threads: the scheduler
    feeds it, the Bluetooth server asks it about period starts.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Forget everything; call at the start of a game."""
        with self._lock:
            self._readings: deque = deque(maxlen=_MAX_READINGS)
            # Counts unbroken runs of the clock as the stick saw them
            self._run = 0
            self._run_open = False
            # From the latest payload, per period: seconds left at each
            # faceoff, and at the start of the period
            self._faceoffs: Dict[int, List[int]] = {}
            self._full: Dict[int, int] = {}
            # Per period: seconds left each time the stick saw the clock
            # stopped. The plays cannot be relied on alone to separate runs:
            # a faceoff play can arrive after the clock is running again,
            # and whistle plays can sit a second above the clock.
            self._stops: Dict[int, List[int]] = {}

    # -- feeding ----------------------------------------------------------

    def observe(self, pbp: dict, now: float) -> None:
        """Take in one play-by-play payload, fetched at `now`."""
        if not isinstance(pbp, dict):
            return
        with self._lock:
            self._note_plays(pbp)
            reading = self._reading_in(pbp, now)
            if reading is None:
                # Clock stopped, intermission, not started: the run is over.
                self._run_open = False
                self._note_stop(pbp)
                return
            period, remaining = reading
            last = self._readings[-1] if self._readings else None
            same_run = (self._run_open and last is not None and last.period == period
                        and remaining <= last.remaining)
            if same_run and remaining == last.remaining:
                return  # the same copy of the feed again
            if not same_run:
                self._run += 1
                self._run_open = True
            self._readings.append(_Reading(period, remaining, now + remaining, self._run))

    @staticmethod
    def _reading_in(pbp: dict, now: float):
        """(period, seconds left) if this payload shows a running clock."""
        if pbp.get("gameState") not in LIVE_STATES:
            return None
        clock = pbp.get("clock")
        if not isinstance(clock, dict) or clock.get("inIntermission") or clock.get("running") is not True:
            return None
        period = _period_of(pbp)
        remaining = clock.get("secondsRemaining")
        if period is None or not isinstance(remaining, int) or isinstance(remaining, bool):
            return None
        return period, remaining

    def _note_stop(self, pbp: dict) -> None:
        """Remember where the clock stood, if this payload shows it stopped during play."""
        clock = pbp.get("clock")
        if (pbp.get("gameState") not in LIVE_STATES or not isinstance(clock, dict)
                or clock.get("inIntermission") or clock.get("running") is not False):
            return
        period = _period_of(pbp)
        remaining = clock.get("secondsRemaining")
        if period is None or not isinstance(remaining, int) or isinstance(remaining, bool):
            return
        stops = self._stops.setdefault(period, [])
        if remaining not in stops:
            stops.append(remaining)

    def _note_plays(self, pbp: dict) -> None:
        plays = _plays(pbp)
        if plays is None:
            return
        faceoffs: Dict[int, List[int]] = {}
        full: Dict[int, int] = {}
        for play in plays:
            kind = play.get("typeDescKey")
            if kind not in ("faceoff", "period-start"):
                continue
            period = _period_of(play)
            remaining = _seconds(play.get("timeRemaining"))
            if period is None or remaining is None:
                continue
            if kind == "faceoff":
                faceoffs.setdefault(period, []).append(remaining)
            else:
                full[period] = remaining
        self._faceoffs, self._full = faceoffs, full

    # -- asking -----------------------------------------------------------

    def _zero_for(self, period: int, remaining: int) -> Optional[float]:
        """
        The zero of the run of the clock in which `remaining` seconds were
        left in `period`, or None if the stick has no reading from that run.
        """
        # The run began at the last faceoff before the event. (Strictly
        # before: the faceoff that follows a goal has the goal's own time.)
        earlier = [f for f in self._faceoffs.get(period, []) if f > remaining]
        if not earlier:
            return None
        run_began = min(earlier)
        # Nor may a reading be from before a stop the stick saw. A reading
        # taken in the very second of a stop is given up too: it cannot be
        # told which side of the stop it was on. (The event's own stop, which
        # can read a second off its play, is not a stop before it.)
        stops = [s for s in self._stops.get(period, []) if s > remaining + 1]
        last_stop = min(stops) if stops else run_began + 1
        readings = [r for r in self._readings
                    if r.period == period and remaining <= r.remaining <= run_began
                    and r.remaining < last_stop]
        if not readings:
            return None
        # A stoppage the plays do not show yet still split the readings
        # into runs as the stick saw them: use only the run nearest the event.
        run = min(readings, key=lambda r: r.remaining).run
        return min(r.zero for r in readings if r.run == run)

    def goal_time(self, pbp: dict, side: str, now: float) -> Optional[float]:
        """
        When the goal that just took `side` ("homeTeam" or "awayTeam") to
        its score in this payload was really scored, or None if it cannot
        be placed on the clock.
        """
        if not isinstance(pbp, dict):
            return None
        with self._lock:
            self._note_plays(pbp)
            where = self._goal_on_clock(pbp, side)
            if where is None:
                return None
            zero = self._zero_for(*where)
            if zero is None:
                return None
            scored_at = zero - where[1]
            if not 0 <= now - scored_at <= MAX_EVENT_AGE_SECONDS:
                return None
            return scored_at

    @staticmethod
    def _goal_on_clock(pbp: dict, side: str):
        """(period, seconds left) at the goal, from its play or the stopped clock."""
        team = pbp.get(side)
        if not isinstance(team, dict):
            return None
        team_id, score = team.get("id"), team.get("score")
        score_key = "homeScore" if side == "homeTeam" else "awayScore"

        found = None
        for play in _plays(pbp) or []:
            details = play.get("details")
            if (play.get("typeDescKey") == "goal" and isinstance(details, dict)
                    and details.get("eventOwnerTeamId") == team_id
                    and details.get(score_key) == score):
                found = play
        if found is not None:
            period = _period_of(found)
            remaining = _seconds(found.get("timeRemaining"))
            if period is None or remaining is None:
                return None
            return period, remaining

        # The play is not in the feed yet. The clock stops at a goal, so a
        # stopped clock still shows when it was scored.
        clock = pbp.get("clock")
        if (pbp.get("gameState") not in LIVE_STATES or not isinstance(clock, dict)
                or clock.get("running") is not False or clock.get("inIntermission")):
            return None
        period = _period_of(pbp)
        remaining = clock.get("secondsRemaining")
        if period is None or not isinstance(remaining, int) or isinstance(remaining, bool):
            return None
        return period, remaining

    def period_start(self) -> Optional[float]:
        """When the puck dropped to start the latest period the stick can place."""
        with self._lock:
            for period in sorted({r.period for r in self._readings}, reverse=True):
                full = self._full.get(period)
                faceoffs = self._faceoffs.get(period, [])
                if full is None or full not in faceoffs:
                    continue
                # Only readings from the opening run: after the opening
                # faceoff and before the next one.
                # A faceoff play can arrive after the clock is running
                # again, so a stop the stick saw ends the opening run as well.
                later = [f for f in faceoffs if f < full]
                later += [s for s in self._stops.get(period, []) if s < full]
                second = max(later) if later else -1
                zeros = [r.zero for r in self._readings
                         if r.period == period and second < r.remaining <= full]
                if zeros:
                    return min(zeros) - full
            return None


def celebration_wait(now: float, goal_at: Optional[float], tv_delay: float) -> float:
    """
    Seconds to wait before celebrating a goal noticed at `now`.

    `goal_at` is when it was really scored (None if unknown) and `tv_delay`
    how far the TV is behind the game. A delay of 0 means "at once".
    """
    if tv_delay <= 0:
        return 0.0
    if goal_at is None:
        return max(0.0, tv_delay + AIM_LATE_SECONDS - MIN_FEED_LAG_SECONDS)
    return max(0.0, goal_at + tv_delay + AIM_LATE_SECONDS - now)
