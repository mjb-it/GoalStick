package com.goalstick.android.bluetooth

import org.json.JSONObject

/**
 * The "Puck dropped" tap: the user saw a period start on their TV.
 *
 * The stick knows when that period really started, so the tap tells it how
 * far the TV is behind the game. What is sent is how long ago the tap was,
 * not when: the stick has no battery clock, so its time and the phone's
 * need not agree.
 */
internal object PuckDrop {

    /**
     * The message for a tap made at [tappedAtMs], sent at [nowMs] (both
     * from the same running clock). Built again for every attempt to send
     * it, so time spent reconnecting is counted.
     */
    fun message(tappedAtMs: Long, nowMs: Long): JSONObject =
        JSONObject()
            .put("type", "puck_drop")
            .put("age_ms", (nowMs - tappedAtMs).coerceAtLeast(0L))

    /** The TV delay, in seconds, the stick set in answer to a tap. */
    fun delayFrom(reply: JSONObject?): Int? {
        val seconds = reply?.opt("celebration_delay_seconds") as? Number ?: return null
        return seconds.toInt().takeIf { it >= 0 }
    }
}
