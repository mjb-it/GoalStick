package com.goalstick.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class WifiInputTest {

    @Test
    fun `a network name and an ordinary password are accepted`() {
        assertNull(WifiInput.problemWith("HomeNet", "correct horse"))
    }

    @Test
    fun `the network name is required`() {
        assertEquals(WifiInput.Problem.NAME_MISSING, WifiInput.problemWith("  ", "correct horse"))
    }

    @Test
    fun `a network name longer than WiFi allows is refused before it is sent`() {
        assertEquals(WifiInput.Problem.NAME_TOO_LONG, WifiInput.problemWith("x".repeat(33), "correct horse"))
        // 32 bytes is the limit, and accented letters take two
        assertEquals(WifiInput.Problem.NAME_TOO_LONG, WifiInput.problemWith("é".repeat(17), "correct horse"))
        assertNull(WifiInput.problemWith("x".repeat(32), "correct horse"))
    }

    @Test
    fun `a password must be 8 to 63 characters`() {
        assertEquals(WifiInput.Problem.PASSWORD_LENGTH, WifiInput.problemWith("HomeNet", ""))
        assertEquals(WifiInput.Problem.PASSWORD_LENGTH, WifiInput.problemWith("HomeNet", "short"))
        assertEquals(WifiInput.Problem.PASSWORD_LENGTH, WifiInput.problemWith("HomeNet", "x".repeat(64)))
        assertNull(WifiInput.problemWith("HomeNet", "x".repeat(63)))
    }

    @Test
    fun `a 64 digit hex key is accepted as it is`() {
        assertNull(WifiInput.problemWith("HomeNet", "0123456789abcdefABCDEF".padEnd(64, '0')))
    }

    // --- what the stick says when it refuses ------------------------------

    @Test
    fun `a refusal for want of the button says what to do`() {
        assertEquals(StickReply.NEEDS_BUTTON, StickReply.of("wifi configuration requires pairing mode"))
    }

    @Test
    fun `a failed join points at the name and password`() {
        assertEquals(
            StickReply.JOIN_FAILED,
            StickReply.of("wifi configuration failed - check the network name and password")
        )
    }

    @Test
    fun `tests sent too quickly are explained`() {
        assertEquals(StickReply.TOO_FAST, StickReply.of("too many test requests"))
    }

    @Test
    fun `a puck drop tap the stick could not match is explained`() {
        assertEquals(StickReply.NO_PERIOD_START, StickReply.of("no recent period start"))
        assertEquals(StickReply.TAP_TOO_OLD, StickReply.of("invalid age_ms"))
    }

    @Test
    fun `a stick too old to know a command says so`() {
        assertEquals(StickReply.NEEDS_UPDATE, StickReply.of("unknown type"))
    }

    @Test
    fun `anything else is passed on as it came`() {
        assertEquals(StickReply.OTHER, StickReply.of("unknown team XYZ"))
        assertEquals(StickReply.OTHER, StickReply.of(null))
    }
}
