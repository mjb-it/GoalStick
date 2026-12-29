package com.goalstick.android.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class GoalStickConfigTest {

    private fun parse(json: String) = GoalStickConfig.fromJson(JSONObject(json))

    @Test
    fun `a stick with no WiFi is sent to WiFi setup`() {
        val config = parse(
            """{"name":"GoalStick-0720","team_abbr":"WSH","celebration_delay_seconds":0,
               "ip_address":null,"wifi_configured":false,"wifi_ssid":null,"wifi_change_allowed":true}"""
        )
        assertTrue(config.needsWifiSetup)
        assertNull(config.wifiSsid)
        assertNull(config.ipAddress)
        assertFalse(config.wifiNeedsButton)
    }

    @Test
    fun `a stick on a network shows it and needs the button to change it`() {
        val config = parse(
            """{"name":"GoalStick-0720","team_abbr":"BOS","celebration_delay_seconds":12,
               "ip_address":"192.168.1.42","wifi_configured":true,"wifi_ssid":"HomeNet","wifi_change_allowed":false}"""
        )
        assertFalse(config.needsWifiSetup)
        assertEquals("HomeNet", config.wifiSsid)
        assertEquals("192.168.1.42", config.ipAddress)
        assertEquals("BOS", config.teamAbbr)
        assertEquals(12, config.celebrationDelaySeconds)
        assertEquals("GoalStick-0720", config.name)
        assertTrue(config.wifiNeedsButton)
    }

    @Test
    fun `once the button has been held WiFi can be changed`() {
        val config = parse("""{"wifi_configured":true,"wifi_ssid":"HomeNet","wifi_change_allowed":true}""")
        assertFalse(config.wifiNeedsButton)
    }

    @Test
    fun `a stick on older software is treated as already set up`() {
        // It does not say anything about WiFi. It only answers at all when
        // it has WiFi, and it refuses a change by itself when the button
        // has not been held.
        val config = parse("""{"team_abbr":"TOR","celebration_delay_seconds":3,"ip_address":"10.0.0.5"}""")
        assertFalse(config.needsWifiSetup)
        assertFalse(config.wifiNeedsButton)
        assertNull(config.wifiSsid)
        assertNull(config.name)
        assertEquals("TOR", config.teamAbbr)
    }
}
