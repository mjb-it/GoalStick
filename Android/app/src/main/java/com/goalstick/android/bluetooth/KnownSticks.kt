package com.goalstick.android.bluetooth

/** A GoalStick this phone has connected to, or one a scan has just found. */
data class KnownStick(val address: String, val name: String)

private const val DEFAULT_NAME = "GoalStick"
private val ADDRESS = Regex("^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

/**
 * Is a Bluetooth device with this name a GoalStick?
 *
 * Sticks name themselves GoalStick-XXXX. Ones on older software show their
 * hostname instead, which by convention also contains "goalstick".
 */
fun isGoalStickName(name: String?): Boolean {
    if (name.isNullOrBlank()) return false
    return name.contains("goalstick", ignoreCase = true) || name.contains("goalpi", ignoreCase = true)
}

/**
 * The sticks this phone has connected to, and which one was used last.
 *
 * The app does not pair, so Android keeps no record of a stick; this list is
 * what lets the app reconnect without a scan. Sticks are identified by
 * address: a stick's name can change (and does, on updating from a version
 * that showed its hostname).
 */
data class KnownSticks(
    val sticks: List<KnownStick> = emptyList(),
    val lastUsed: String? = null
) {
    fun knows(address: String): Boolean = find(address) != null

    private fun find(address: String): KnownStick? =
        sticks.firstOrNull { it.address.equals(address, ignoreCase = true) }

    /** The stick to connect to when nothing else has been chosen. */
    fun preferred(): KnownStick? = connectOrder().firstOrNull()

    /** The stick used last, then the others in the order they were added. */
    fun connectOrder(): List<KnownStick> {
        val last = lastUsed?.let { find(it) } ?: return sticks
        return listOf(last) + sticks.filter { it !== last }
    }

    /** Add a stick, or update its name, and make it the one to use. */
    fun remember(address: String, name: String?): KnownSticks {
        val key = address.uppercase()
        val clean = name?.replace(Regex("\\s+"), " ")?.trim().orEmpty()
        val existing = find(key)
        val entry = KnownStick(key, clean.ifEmpty { existing?.name ?: DEFAULT_NAME })
        val updated = if (existing == null) sticks + entry else sticks.map { if (it === existing) entry else it }
        return KnownSticks(updated, key)
    }

    /** Make a known stick the one to use. */
    fun markUsed(address: String): KnownSticks {
        val stick = find(address) ?: return this
        return copy(lastUsed = stick.address)
    }

    fun forget(address: String): KnownSticks {
        val stick = find(address) ?: return this
        return KnownSticks(sticks.filter { it !== stick }, lastUsed.takeIf { it != stick.address })
    }

    /** Of the devices a scan found, the GoalSticks worth offering to the user. */
    fun newSticks(found: List<KnownStick>, declined: Set<String> = emptySet()): List<KnownStick> {
        val skip = declined.map { it.uppercase() }.toSet()
        return found
            .map { it.copy(address = it.address.uppercase()) }
            .filter { isGoalStickName(it.name) && !knows(it.address) && it.address !in skip }
            .distinctBy { it.address }
    }

    /** One line per stick, "address<TAB>name"; first a "last<TAB>address" line. */
    fun encode(): String =
        (listOf("last\t${lastUsed.orEmpty()}") + sticks.map { "${it.address}\t${it.name}" }).joinToString("\n")

    companion object {
        /**
         * Load a saved list. [legacyAddress] is the single stick remembered
         * by app versions before the list existed; it is used only when
         * there is no saved list.
         */
        fun decode(saved: String?, legacyAddress: String? = null): KnownSticks {
            if (saved.isNullOrBlank()) {
                val legacy = legacyAddress?.uppercase()?.takeIf { ADDRESS.matches(it) }
                return if (legacy != null) KnownSticks().remember(legacy, null) else KnownSticks()
            }
            var last: String? = null
            val sticks = mutableListOf<KnownStick>()
            for (line in saved.split("\n")) {
                val parts = line.split("\t", limit = 2)
                if (parts.size != 2) continue
                val (first, second) = parts
                if (first == "last") {
                    last = second.uppercase()
                } else if (ADDRESS.matches(first.uppercase()) && sticks.none { it.address == first.uppercase() }) {
                    sticks += KnownStick(first.uppercase(), second.trim().ifEmpty { DEFAULT_NAME })
                }
            }
            return KnownSticks(sticks, last?.takeIf { l -> sticks.any { it.address == l } })
        }
    }
}
