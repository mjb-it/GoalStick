package com.goalstick.android.data

/** Checks WiFi details before they are sent; the stick applies the same rules. */
object WifiInput {
    enum class Problem { NAME_MISSING, NAME_TOO_LONG, PASSWORD_LENGTH }

    private val HEX_KEY = Regex("^[0-9a-fA-F]{64}$")

    /** The first thing wrong with these details, or null if they can be sent. */
    fun problemWith(ssid: String, password: String): Problem? = when {
        ssid.isBlank() -> Problem.NAME_MISSING
        ssid.toByteArray(Charsets.UTF_8).size > 32 -> Problem.NAME_TOO_LONG
        password.length !in 8..63 && !HEX_KEY.matches(password) -> Problem.PASSWORD_LENGTH
        else -> null
    }
}

/** The stick's error replies the app has something better to say about. */
enum class StickReply {
    NEEDS_BUTTON, JOIN_FAILED, TOO_FAST, OTHER;

    companion object {
        fun of(message: String?): StickReply = when {
            message == null -> OTHER
            message.contains("requires pairing mode") -> NEEDS_BUTTON
            message.contains("wifi configuration failed") -> JOIN_FAILED
            message.contains("too many test requests") -> TOO_FAST
            else -> OTHER
        }
    }
}
