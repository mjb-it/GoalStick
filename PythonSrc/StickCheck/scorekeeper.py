from nhlpy import NHLClient
from typing import Dict, Optional
from datetime import datetime
from dateutil.parser import parse
from zoneinfo import ZoneInfo
import logging
import time
log = logging.getLogger(__name__)

# All game times displayed in Eastern Time
EASTERN_TZ = ZoneInfo("America/New_York")

# NHL API gameState values
LIVE_STATES = ("LIVE", "CRIT")
# "OVER" is reported between the final horn and FINAL.
FINAL_STATES = ("OVER", "FINAL", "OFF")
# NHL API gameScheduleState values that mean the game will not be played today
ABANDONED_SCHEDULE_STATES = ("PPD", "SUSP", "CNCL")

PLAY_BY_PLAY_URL = "https://api-web.nhle.com/v1/gamecenter/{game_id}/play-by-play"
FEED_TIMEOUT_SECONDS = 10.0
# After this many failed fresh fetches in a row, the normal (cached) feed
# is used for the rest of the game.
MAX_FRESH_FETCH_FAILURES = 5


def fetch_uncached_play_by_play(game_id, http=None) -> dict:
    """
    Play-by-play straight from the NHL, not from its CDN.

    The CDN keeps each copy of the feed for up to 20 s, which makes every
    clock reading up to 20 s stale. An address it has not seen before is
    passed through, so each request carries a new query string.
    """
    if http is None:
        import httpx
        http = httpx
    response = http.get(PLAY_BY_PLAY_URL.format(game_id=game_id),
                        params={"_": str(time.time_ns())},
                        timeout=FEED_TIMEOUT_SECONDS, follow_redirects=True)
    response.raise_for_status()
    payload = response.json()
    # Anything else would read as "game not live" on every check, and
    # the cached feed would never get its turn.
    if not isinstance(payload, dict) or not isinstance(payload.get("gameState"), str):
        raise ValueError("answer is not a play-by-play payload")
    return payload


class NoGamesToday(ValueError):
    """The schedule was fetched and has no games at all today."""


def _is_terminal(game_state: Optional[str], schedule_state: Optional[str]) -> bool:
    """True when nothing more will happen for this game today."""
    return game_state in FINAL_STATES or schedule_state in ABANDONED_SCHEDULE_STATES


class Game:
    def __init__(self, game: Dict):
        self.game_id = game["id"]
        self.state = game["gameState"]
        self.schedule_state = game.get("gameScheduleState", "OK")
        self.away_team = game["awayTeam"]["abbrev"]
        self.home_team = game["homeTeam"]["abbrev"]
        self.my_team_location: Optional[str] = None
        self.scheduled_timestamp: float = parse(game["startTimeUTC"]).timestamp()
        self.is_live = self.state in LIVE_STATES

    @property
    def is_abandoned(self) -> bool:
        """Postponed, suspended or cancelled."""
        return self.schedule_state in ABANDONED_SCHEDULE_STATES

class GameSchedule:
    def __init__(self, my_team_abbr: str = "WSH"):
        log.info(f"Initializing game schedule for {my_team_abbr}")
        self.my_game_today: Optional[Game] = None
        self._my_team = my_team_abbr
        self._client = NHLClient()
        self._set_schedule(self._client.schedule.daily_schedule())

    def _set_schedule(self, games: Dict) -> None:
        if len(games["games"]) == 0:
            raise NoGamesToday("No games found for today")
        else:
            log.info(f"Found {len(games['games'])} games for today")
        for game in games["games"]:
            current_game = Game(game)
            game_time_et = datetime.fromtimestamp(current_game.scheduled_timestamp, tz=EASTERN_TZ)
            log.info(f"{current_game.away_team} vs {current_game.home_team} at {game_time_et.strftime('%I:%M %p %Z')}")
            if self._my_team in (current_game.away_team, current_game.home_team):
                if current_game.is_abandoned:
                    log.info(f"Game for {self._my_team} is {current_game.schedule_state} - skipping")
                    continue
                log.info(f"Found game for {self._my_team}, stopping search.")
                self.my_team_location = "homeTeam" if current_game.home_team == self._my_team else "awayTeam"
                self.my_game_today = current_game
                self.my_game_today.my_team_location = self.my_team_location
                break

class ScoreKeeper:
    def __init__(self, my_game: Game, game_clock=None, fresh_feed: bool = False,
                 monotonic=time.monotonic):
        self.my_game = my_game
        self._client = NHLClient()
        self.last_score: int = 0
        # Places goals and period starts on the game clock (game_clock.py).
        # Optional: without it goals are still found, just not timed.
        self.game_clock = game_clock
        if game_clock is not None:
            game_clock.reset()
        # When the goal check_for_goal() last reported was really scored
        # (a monotonic time), or None if that could not be worked out.
        self.last_goal_time: Optional[float] = None
        self._monotonic = monotonic
        self._fresh_feed = fresh_feed
        self._fresh_failures = 0
        self._http = None
        # Joining a game already under way, the first successful poll only
        # records the score. Otherwise a service (re)start in the middle of a
        # game would see e.g. 3 > 0 and celebrate a goal that was scored an
        # hour ago. A game seen before it started (is_in_play) starts at 0.
        self._baseline_set = False
        self._game_ended = False
        self._consecutive_errors = 0

    @property
    def has_ended(self) -> bool:
        """True once the game is final, postponed, suspended or cancelled."""
        return self._game_ended

    @property
    def consecutive_errors(self) -> int:
        """Failed score checks in a row; the scheduler backs off on this."""
        return self._consecutive_errors

    def _fresh_http(self):
        """One connection kept open across fetches; a TLS handshake every 2 s is heavy on a Pi Zero."""
        if self._http is None:
            import httpx
            self._http = httpx.Client()
        return self._http

    def _fetch_play_by_play(self) -> Dict:
        """The current play-by-play, also shown to the game clock."""
        payload = None
        fresh_error: Optional[Exception] = None
        if self._fresh_feed and self._fresh_failures < MAX_FRESH_FETCH_FAILURES:
            try:
                payload = fetch_uncached_play_by_play(self.my_game.game_id, http=self._fresh_http())
                self._fresh_failures = 0
            except Exception as e:
                fresh_error = e
                self._http = None  # a broken connection is not reused
        if payload is None:
            payload = self._client.game_center.play_by_play(game_id=self.my_game.game_id)
            if fresh_error is not None:
                # Counted only now that the cached feed has answered: when
                # both fail it is the network, not the fresh feed.
                self._fresh_failures += 1
                if self._fresh_failures >= MAX_FRESH_FETCH_FAILURES:
                    log.warning(f"Fresh feed failed {self._fresh_failures} times in a row ({fresh_error}) - "
                                "using the cached feed for the rest of this game")
                else:
                    log.debug(f"Fresh feed failed ({fresh_error}) - using the cached feed for this check")
        if self.game_clock is not None:
            try:
                self.game_clock.observe(payload, self._monotonic())
            except Exception:
                log.exception("Game clock could not take in the feed")
        return payload

    def _goal_time(self, play_by_play: Dict) -> Optional[float]:
        if self.game_clock is None:
            return None
        try:
            return self.game_clock.goal_time(play_by_play, self.my_game.my_team_location,
                                             self._monotonic())
        except Exception:
            log.exception("Game clock could not place the goal")
            return None

    def is_in_play(self) -> bool:
        """Check if game is still in play. Uses cached state if game has ended."""
        if self._game_ended:
            return False
        try:
            # Play-by-play, not the boxscore: it carries the same state, and
            # the game clock needs to see the opening seconds of the period.
            play_by_play = self._fetch_play_by_play()
            state = play_by_play.get("gameState")
            schedule_state = play_by_play.get("gameScheduleState")
            self._consecutive_errors = 0
            if _is_terminal(state, schedule_state):
                log.info(f"Game is over (state={state}, schedule={schedule_state})")
                self._game_ended = True
                return False
            if state not in LIVE_STATES and not self._baseline_set:
                # Seen before puck drop, so the score is known to be 0-0:
                # a goal scored before the first score poll is a real one.
                self._baseline_set = True
                self.last_score = 0
            return state in LIVE_STATES
        except Exception as e:
            self._consecutive_errors += 1
            log.error(f"Error checking game state ({self._consecutive_errors} in a row): {e}")
            return False

    def check_for_goal(self) -> tuple[bool, bool]:
        """
        Check if we scored and if game is still in play.
        Returns (scored: bool, game_in_play: bool)
        Uses single API call to play-by-play which contains both score and game state.
        After a goal, last_goal_time says when it was really scored.
        """
        if self._game_ended:
            return False, False

        try:
            play_by_play = self._fetch_play_by_play()

            # Check game state
            state = play_by_play.get("gameState")
            schedule_state = play_by_play.get("gameScheduleState")

            if _is_terminal(state, schedule_state):
                log.info(f"Game is over (state={state}, schedule={schedule_state})")
                self._consecutive_errors = 0
                self._game_ended = True
                return False, False

            if state not in LIVE_STATES:
                # Not live but not over either (e.g. a brief PRE/FUT blip):
                # nothing to score on, keep watching. The scheduler bounds
                # how long a game is monitored.
                self._consecutive_errors = 0
                return False, True

            # Check score
            current_score = int(play_by_play[self.my_game.my_team_location]["score"])
            # Only now is the poll known to be good (a payload without a
            # score raises above and is counted as an error).
            self._consecutive_errors = 0

            if not self._baseline_set:
                self._baseline_set = True
                self.last_score = current_score
                if current_score:
                    log.info(f"Joined game in progress - starting from score {current_score}")
                return False, True

            if current_score > self.last_score:
                self.last_score = current_score
                self.last_goal_time = self._goal_time(play_by_play)
                return True, True
            elif current_score < self.last_score:
                # Score correction (rare but possible)
                self.last_score = current_score
                log.warning(f"Score corrected: {current_score}")
                return False, True
            else:
                return False, True
        except Exception as e:
            self._consecutive_errors += 1
            log.error(f"Error checking score ({self._consecutive_errors} in a row): {e}")
            return False, True  # Assume game still in play on error
