# Goal Timing and Puck Drop Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fire the lights when a goal shows on the TV, by timing goals from the feed's game clock, and let one tap at a period start set the TV delay.

**Architecture:** A new pure module, `game_clock.py`, turns play-by-play payloads into "when did this really happen" answers. `ScoreKeeper` feeds it every payload and asks it for each goal's time; the scheduler turns that into a timer; the Bluetooth handler asks it for the last period start when the app sends a tap.

**Tech Stack:** Python 3 (pytest, httpx via nhl-api-py), Kotlin/Android (JUnit4, org.json).

**Spec:** `docs/superpowers/specs/2027-01-02-puck-drop-sync-design.md`

## Global Constraints

- All event times are `time.monotonic()` values; no wall-clock timestamps cross Bluetooth.
- `AIM_LATE_SECONDS = 3`, `TYPICAL_FEED_LAG_SECONDS = 25`, `MAX_EVENT_AGE_SECONDS = 120`, delay range 0-180.
- Uncached fetch falls back to the nhlpy call after 5 failures in a row, for the rest of the game.
- Fast pre-game checks: every `check_interval` (2 s) from the scheduled start to 30 minutes after.
- Stick error text for a tap that matches nothing: `no recent period start`.
- Run Python tests with `cd PythonSrc && ../.venv/bin/pytest -q`; Android with `cd Android && JAVA_HOME=/opt/homebrew/opt/openjdk@17 ./gradlew testDebugUnitTest`.

## Review Focus

1. A stoppage between a clock reading and a goal (reading from an earlier run of the clock): the goal must not be placed early. Test in Task 1.
2. The faceoff after a goal has the same `timeRemaining` as the goal: it must not cut the goal off from its readings. Test in Task 1.
3. The goal play missing from the payload that first shows the new score: fall back to the stopped clock. Test in Task 1.
4. Joining mid-period or a payload without `clock`/`plays`: no crash, goal handled by the fallback lag. Tests in Tasks 1 and 2.
5. A tap with `age_ms` that is negative, huge, a bool or a string, and a tap when the only period start is older than 180 s: nothing saved. Tests in Task 4.

---

### Task 1: `game_clock.py`

**Files:** Create `PythonSrc/StickCheck/game_clock.py`, `PythonSrc/tests/test_game_clock.py`

**Produces:**
- `class GameClock` (thread-safe): `reset()`, `observe(pbp: dict, now: float) -> None`, `goal_time(pbp: dict, team_id: int, now: float) -> Optional[float]`, `period_start() -> Optional[float]`.
- `celebration_wait(now: float, goal_at: Optional[float], tv_delay: float) -> float`.

- [ ] Tests: a reading places a goal (`zero - remaining`); earliest of several readings wins; reading before a stoppage is ignored (by the faceoff list and by an observed stopped clock); post-goal faceoff at the goal's own time does not block it; goal play missing uses the stopped clock; other team's goal is not used; shootout, missing clock, estimate older than 120 s or in the future return None; period start from the opening run, also when joined mid-run, not from a later run; `reset()` forgets; `celebration_wait` for placed, unplaced, zero delay and already-past.
- [ ] Run: fail (module missing). Implement. Run: pass. Commit.

### Task 2: ScoreKeeper feeds the clock and fetches uncached

**Files:** Modify `PythonSrc/StickCheck/scorekeeper.py`, `PythonSrc/tests/test_scorekeeper.py`

**Consumes:** `GameClock`. **Produces:** `ScoreKeeper(my_game, game_clock=None, fresh_feed=False, monotonic=time.monotonic)`, attribute `last_goal_time: Optional[float]`; `is_in_play()` now reads play-by-play and counts errors in `consecutive_errors`.

- [ ] Tests: every successful payload is observed; `last_goal_time` set on a goal and None when it cannot be placed; `is_in_play` tests moved from boxscore to play-by-play; uncached fetch used when `fresh_feed`, falls back per call on failure and stops trying after 5 in a row.
- [ ] Implement, run, commit.

### Task 3: Scheduler timing

**Files:** Modify `PythonSrc/StickCheck/scheduler.py`, `PythonSrc/tests/test_scheduler.py`

**Produces:** `StickCheckScheduler.game_clock`; goals scheduled with `celebration_wait`; `_wait_for_game_start` interval and backoff.

- [ ] Tests: placed goal fires at goal + delay + 3; unplaced goal at notice + delay + 3 - 25; zero delay fires at once; wait interval is 2 s inside the 30-minute window and 30 s outside; wait backs off on errors.
- [ ] Implement, run, commit.

### Task 4: `puck_drop` command

**Files:** Modify `PythonSrc/StickCheck/bluetooth_server.py`, `PythonSrc/main.py`, `PythonSrc/tests/test_bluetooth_protocol.py`, `PythonSrc/README.md`

**Produces:** `CommandHandler(..., game_clock=None, monotonic=time.monotonic)`, `BluetoothCommandServer(..., game_clock=None)`; reply `{"status":"ok","celebration_delay_seconds":N}`.

- [ ] Tests: delay saved and returned; rounding; no start known, start over 180 s before the tap, tap before the start: error and nothing saved; bad `age_ms`; no clock wired.
- [ ] Implement, wire in `main.py`, update README (protocol table, live-game notes), run, commit.

### Task 5: App

**Files:** Create `Android/app/src/main/java/com/goalstick/android/bluetooth/PuckDrop.kt`, `Android/app/src/test/java/com/goalstick/android/bluetooth/PuckDropTest.kt`; modify `BluetoothManager.kt`, `MainViewModel.kt`, `MainActivity.kt`, `data/WifiInput.kt`, `activity_main.xml`, `strings.xml`, `Android/README.md`, `app/build.gradle` (0.7.0 / 7), `PythonSrc/pyproject.toml` (0.7.0).

**Produces:** `PuckDrop.message(tappedAtMs, nowMs): JSONObject`, `PuckDrop.delayFrom(reply: JSONObject?): Int?`, `StickReply.NO_PERIOD_START`, `StickReply.NEEDS_UPDATE`, `BluetoothManager.sendPuckDrop(tappedAtMs)`, `MainViewModel.puckDropped(tappedAtMs)`, `UiEvent.DelaySynced(seconds)`.

- [ ] Tests: `age_ms` grows between two builds of the message and is never negative; delay parsed from the reply; the two new `StickReply` values.
- [ ] Implement, run unit tests, build the debug APK, commit.

### Task 6: Replay and deploy

- [ ] Replay the recorded payloads (scratchpad) through `GameClock`; compare cached and uncached goal times; adjust the three constants if the data says so.
- [ ] Full Python and Android test runs; whole-branch review; deploy to the sticks and the phone.
