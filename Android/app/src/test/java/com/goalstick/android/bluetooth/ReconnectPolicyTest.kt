package com.goalstick.android.bluetooth

import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Test

class ReconnectPolicyTest {

    private class Scenario(
        vararg outcomes: Attempt<String>,
        private val reconnects: Boolean = true
    ) {
        private val queue = ArrayDeque(outcomes.toList())
        var attempts = 0
        var reconnectCalls = 0

        fun run(resendAfterSent: Boolean = true): Attempt<String> = runBlocking {
            exchangeWithReconnect(
                resendAfterSent = resendAfterSent,
                attempt = { attempts++; queue.removeFirst() },
                reconnect = { reconnectCalls++; reconnects }
            )
        }
    }

    @Test
    fun `an answer is returned as it is`() {
        val s = Scenario(Attempt.Answered("pong"))
        assertEquals(Attempt.Answered("pong"), s.run())
        assertEquals(0, s.reconnectCalls)
    }

    @Test
    fun `a link the stick closed while idle is reopened and the request sent again`() {
        // The stick hangs up on a client that has been silent for a minute,
        // and when it enters or leaves pairing mode. The app only finds out
        // at the next request.
        val s = Scenario(Attempt.LinkLost(sent = false), Attempt.Answered("pong"))
        assertEquals(Attempt.Answered("pong"), s.run())
        assertEquals(1, s.reconnectCalls)
        assertEquals(2, s.attempts)
    }

    @Test
    fun `when the stick cannot be reached again the link is reported lost`() {
        val s = Scenario(Attempt.LinkLost(sent = false), reconnects = false)
        assertEquals(Attempt.LinkLost(sent = false), s.run())
        assertEquals(1, s.attempts)
    }

    @Test
    fun `there is only one second try`() {
        val s = Scenario(Attempt.LinkLost(sent = false), Attempt.LinkLost(sent = false))
        assertEquals(Attempt.LinkLost(sent = false), s.run())
        assertEquals(1, s.reconnectCalls)
        assertEquals(2, s.attempts)
    }

    @Test
    fun `a request the stick is slow to answer is not sent twice`() {
        // It may still be working on it (joining a WiFi network takes a while).
        val s = Scenario(Attempt.TimedOut)
        assertEquals(Attempt.TimedOut, s.run())
        assertEquals(0, s.reconnectCalls)
        assertEquals(1, s.attempts)
    }

    @Test
    fun `a request that may have arrived is resent only when that is harmless`() {
        val wifi = Scenario(Attempt.LinkLost(sent = true), Attempt.Answered("ok"))
        assertEquals(Attempt.LinkLost(sent = true), wifi.run(resendAfterSent = false))
        assertEquals(0, wifi.reconnectCalls)

        val ping = Scenario(Attempt.LinkLost(sent = true), Attempt.Answered("pong"))
        assertEquals(Attempt.Answered("pong"), ping.run(resendAfterSent = true))
    }

    @Test
    fun `a request that never left is always safe to send again`() {
        val s = Scenario(Attempt.LinkLost(sent = false), Attempt.Answered("ok"))
        assertEquals(Attempt.Answered("ok"), s.run(resendAfterSent = false))
    }
}
