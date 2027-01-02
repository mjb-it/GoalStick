# Goal timing and puck drop sync: design

**Status:** approved 2027-01-02 (reworked the same day after recording a live
puck drop; the first version timed everything from when the stick noticed an
event, which the recording showed cannot work)

## Why

The lights fire 5-20 s before the goal shows on the TV, by a different amount
for every goal, so the lights spoil the goal. The slider cannot fix an error
that changes from goal to goal.

## What the feed does (recorded 2027-01-02, EDM at DET, goal at 0:14)

- The NHL rebuilds the play-by-play about every 15 s. Its CDN then holds each
  copy for up to 20 s (`max-age=19`). A request with a unique query string
  skips the CDN copy.
- The stick therefore notices an event 10-45 s after it happened. The 0:14
  goal showed up 22 s late without the CDN copy and 27 s late with it.
- The payload carries the game clock (`clock.secondsRemaining`, `running`)
  and every play's `timeRemaining`. Readings taken while the clock runs were
  within about 3 s of each other without the CDN copy, 8 s with it.

## Goals

- Lights fire when the goal shows on the TV, aimed 3 s late: early is a
  spoiler, late is not.
- One tap at a period start sets how far the TV is behind the game.

**Not goals:** beating the feed. A TV less than about 30 s behind the live
game sees the goal before the feed posts it, and the lights will be late.

**It has failed if** the lights beat the TV more often than they do now, or a
stray tap changes the delay.

## Approaches

- **A. Time goals from the game clock (picked).** Work out when each goal and
  each period start really happened, and fire at goal time + TV delay.
- **B. Time from when the stick notices (first design).** Simple, but the
  notice lag is random, so the lights stay off by up to 20 s.
- **C. Tap on a goal.** Same maths as A for calibration; could be added.

## Stick

- **Clock readings.** Every payload in which the clock is running gives one
  reading: "at this moment the period clock had R seconds left", kept as the
  moment the clock would reach zero if it never stopped. Readings are kept
  per period and per unbroken run of the clock.
- **Placing an event.** For an event with R seconds left: take the readings
  from the same run of the clock (after the last faceoff before the event
  and after the last stopped clock the stick saw before it) and use the
  earliest "zero". A stale copy of
  the feed makes a reading late, never early, so the earliest is the best.
  Event time = zero - R.
- **Goals.** The goal's `timeRemaining` comes from its play; if the play is
  not in the payload yet, from the stopped clock. Lights fire at goal time +
  TV delay + 3 s, or at once if that has passed.
- **Goal that cannot be placed** (no reading in that run, shootout, an
  estimate over 75 s old): assume the feed's shortest lag, 10 s. Fire at
  notice time + TV delay + 3 s - 10 s, or at once. (Changed in review from
  the usual lag, 25 s: half of such goals would have fired early. These
  goals now land 10-20 s late.)
- **Feed.** Fetch without the CDN copy (my call: same number of requests,
  readings about 3x better). If that fails 5 times in a row while the normal
  cached request works, use the cached request for the rest of the game.
- **Checking sooner.** While waiting for the game, check every 2 s from the
  scheduled start until 30 minutes after it, using play-by-play, so the
  opening run of the clock is read. Failed checks back off as in a live game.
- **Setting.** `celebration_delay_seconds` keeps its name and 0-180 range and
  now means "how far the TV is behind the game". 0 still means "fire at once".
- **New command.** `{"type":"puck_drop","age_ms":1234}`; `age_ms` is how long
  ago the button was tapped (the Pi has no battery clock, so no timestamps).
  Delay = tap time - latest known period start, rounded. From 0 to 180 s it is
  saved and returned as `celebration_delay_seconds`. Otherwise nothing changes
  and the stick answers `no recent period start`.

## App

In the delay section, under the slider:

    TV Delay (seconds)
    [-------o-----------------]  41s
    [      Puck dropped       ]
    Tap when a period starts on your TV.

- The tap time is taken at the press; `age_ms` is worked out again for each
  send attempt, so a Bluetooth reconnect does not skew it.
- Success: "TV delay set to 41 s", slider moves to match.
- No period start known: "The stick hasn't seen a period start in the last
  3 minutes. Try again at the next one."
- Stick on older code (`unknown type`): "Update the stick to use this."

## Testing

- Unit tests for the clock maths, the goal lookup, the command, the waits.
- Replay of tonight's recorded payloads through the clock maths, comparing
  the cached and uncached views of the same goals.
- A live game with the TV on is the only real test of the result.
