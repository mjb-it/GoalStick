package com.goalstick.android.bluetooth

import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PuckDropTest {

    @Test
    fun `the message says how long ago the button was tapped`() {
        val message = PuckDrop.message(tappedAtMs = 10_000, nowMs = 10_350)
        assertEquals("puck_drop", message.getString("type"))
        assertEquals(350L, message.getLong("age_ms"))
    }

    @Test
    fun `a message sent again after a reconnect carries the later age`() {
        // The stick hung up while idle; reopening the link took 3 s. The tap
        // is the same tap, so the second copy must say it is 3 s older.
        var now = 10_200L
        val sent = mutableListOf<Long>()
        val outcomes = ArrayDeque<Attempt<String>>(
            listOf(Attempt.LinkLost(sent = false), Attempt.Answered("ok"))
        )
        runBlocking {
            exchangeWithReconnect(
                resendAfterSent = true,
                attempt = {
                    sent += PuckDrop.message(tappedAtMs = 10_000, nowMs = now).getLong("age_ms")
                    outcomes.removeFirst()
                },
                reconnect = { now += 3_000; true }
            )
        }
        assertEquals(listOf(200L, 3_200L), sent)
    }

    @Test
    fun `the age is never negative`() {
        assertEquals(0L, PuckDrop.message(tappedAtMs = 10_000, nowMs = 9_990).getLong("age_ms"))
    }

    @Test
    fun `the delay the stick worked out is read from its reply`() {
        val reply = JSONObject("""{"status":"ok","celebration_delay_seconds":41}""")
        assertEquals(41, PuckDrop.delayFrom(reply))
    }

    @Test
    fun `a reply without a usable delay gives none`() {
        assertNull(PuckDrop.delayFrom(null))
        assertNull(PuckDrop.delayFrom(JSONObject("""{"status":"ok"}""")))
        assertNull(PuckDrop.delayFrom(JSONObject("""{"status":"ok","celebration_delay_seconds":"soon"}""")))
        assertNull(PuckDrop.delayFrom(JSONObject("""{"status":"ok","celebration_delay_seconds":-4}""")))
    }
}
