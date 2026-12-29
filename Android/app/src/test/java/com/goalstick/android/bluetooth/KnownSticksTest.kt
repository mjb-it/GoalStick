package com.goalstick.android.bluetooth

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class KnownSticksTest {

    private val a = "B8:27:EB:67:07:20"
    private val b = "B8:27:EB:11:3A:9C"
    private val c = "B8:27:EB:22:51:F2"

    private fun three() = KnownSticks()
        .remember(a, "GoalStick-0720")
        .remember(b, "GoalStick-3A9C")
        .remember(c, "GoalStick-51F2")

    // --- recognising a stick ---------------------------------------------

    @Test
    fun `a stick is recognised by its name`() {
        assertTrue(isGoalStickName("GoalStick-0720"))
        assertTrue(isGoalStickName("GoalStick"))
    }

    @Test
    fun `sticks still named after their hostname are recognised`() {
        assertTrue(isGoalStickName("goalstick585"))
        assertTrue(isGoalStickName("GoalPi"))
    }

    @Test
    fun `other devices are not offered`() {
        assertFalse(isGoalStickName("Pixel Buds"))
        assertFalse(isGoalStickName(""))
        assertFalse(isGoalStickName(null))
    }

    // --- remembering -------------------------------------------------------

    @Test
    fun `a new phone knows no sticks`() {
        assertTrue(KnownSticks().sticks.isEmpty())
        assertTrue(KnownSticks().connectOrder().isEmpty())
        assertNull(KnownSticks().preferred())
    }

    @Test
    fun `connecting to a stick remembers it as the one to use`() {
        val known = KnownSticks().remember(a, "GoalStick-0720")
        assertEquals(listOf(KnownStick(a, "GoalStick-0720")), known.sticks)
        assertEquals(KnownStick(a, "GoalStick-0720"), known.preferred())
    }

    @Test
    fun `a stick that was renamed is updated not duplicated`() {
        // The stick used to show its hostname; an update gives it GoalStick-XXXX.
        val known = KnownSticks().remember(a, "goalstick585").remember(a.lowercase(), "GoalStick-0720")
        assertEquals(listOf(KnownStick(a, "GoalStick-0720")), known.sticks)
    }

    @Test
    fun `a name the phone could not read does not erase the one we have`() {
        val known = KnownSticks().remember(a, "GoalStick-0720").remember(a, null).remember(a, " ")
        assertEquals("GoalStick-0720", known.sticks.single().name)
    }

    @Test
    fun `a stick with no readable name still gets one to show`() {
        assertEquals("GoalStick", KnownSticks().remember(a, null).sticks.single().name)
    }

    // --- which stick to try ---------------------------------------------------

    @Test
    fun `the stick used last is tried first then the others as they were added`() {
        val known = three().markUsed(b)
        assertEquals(listOf(b, a, c), known.connectOrder().map { it.address })
    }

    @Test
    fun `picking a stick this phone does not know changes nothing`() {
        assertEquals(three(), three().markUsed("00:00:00:00:00:00"))
    }

    @Test
    fun `forgetting a stick removes it`() {
        val known = three().forget(b)
        assertEquals(listOf(a, c), known.sticks.map { it.address })
        assertFalse(known.knows(b))
    }

    @Test
    fun `forgetting the stick in use leaves the others to try`() {
        val known = three().forget(c)   // c was remembered last, so it is the one in use
        assertEquals(listOf(a, b), known.connectOrder().map { it.address })
    }

    // --- sticks found by a scan -----------------------------------------------

    @Test
    fun `only sticks this phone has not connected to are offered`() {
        val found = listOf(
            KnownStick(a, "GoalStick-0720"),
            KnownStick(b, "GoalStick-3A9C"),
            KnownStick("11:22:33:44:55:66", "Pixel Buds")
        )
        val known = KnownSticks().remember(a, "GoalStick-0720")
        assertEquals(listOf(KnownStick(b, "GoalStick-3A9C")), known.newSticks(found))
    }

    @Test
    fun `a stick reported twice by the scan is offered once`() {
        val found = listOf(KnownStick(b, "GoalStick-3A9C"), KnownStick(b.lowercase(), "GoalStick-3A9C"))
        assertEquals(1, KnownSticks().newSticks(found).size)
    }

    @Test
    fun `sticks the user declined are not offered again`() {
        val found = listOf(KnownStick(b, "GoalStick-3A9C"))
        assertTrue(KnownSticks().newSticks(found, declined = setOf(b)).isEmpty())
    }

    // --- surviving an app restart ---------------------------------------------

    @Test
    fun `the list survives being saved and loaded`() {
        val known = three().markUsed(a)
        assertEquals(known, KnownSticks.decode(known.encode()))
    }

    @Test
    fun `odd characters in a name cannot corrupt the saved list`() {
        val known = KnownSticks().remember(a, "Goal\tStick\n0720").remember(b, "GoalStick-3A9C")
        val loaded = KnownSticks.decode(known.encode())
        assertEquals(2, loaded.sticks.size)
        assertEquals(listOf(a, b), loaded.sticks.map { it.address })
    }

    @Test
    fun `nothing saved or a damaged save means no sticks`() {
        assertEquals(KnownSticks(), KnownSticks.decode(null))
        assertEquals(KnownSticks(), KnownSticks.decode(""))
        assertEquals(KnownSticks(), KnownSticks.decode("not an address\tname\n\n\t"))
    }

    @Test
    fun `the stick remembered by the previous app version is carried over`() {
        val known = KnownSticks.decode(null, legacyAddress = a)
        assertEquals(a, known.preferred()?.address)
    }

    @Test
    fun `a saved list wins over the previous version's single stick`() {
        val saved = KnownSticks().remember(b, "GoalStick-3A9C").encode()
        assertEquals(listOf(b), KnownSticks.decode(saved, legacyAddress = a).sticks.map { it.address })
    }
}
