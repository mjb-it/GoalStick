package com.goalstick.android.data

data class ConfigurationData(
    val wifiSsid: String,
    val wifiPassword: String,
    val teamAbbr: String,
    val celebrationDelaySeconds: Int = 0
)

/** What a stick reports about itself in answer to `get_config`. */
data class GoalStickConfig(
    val teamAbbr: String?,
    val celebrationDelaySeconds: Int,
    val ipAddress: String? = null,
    /** The name the stick gives itself, when it says. */
    val name: String? = null,
    /** Null when the stick's software is too old to say. */
    val wifiConfigured: Boolean? = null,
    val wifiSsid: String? = null,
    /** Null when the stick's software is too old to say. */
    val wifiChangeAllowed: Boolean? = null
) {
    /** The stick has no network at all: nothing else is worth doing first. */
    val needsWifiSetup: Boolean get() = wifiConfigured == false

    /**
     * The stick will refuse a WiFi change until its button has been held.
     * A stick too old to say is simply tried: it refuses by itself.
     */
    val wifiNeedsButton: Boolean get() = wifiChangeAllowed == false

    companion object {
        fun fromJson(json: org.json.JSONObject): GoalStickConfig {
            // optString() turns a JSON null into the text "null".
            fun text(key: String): String? =
                if (json.isNull(key)) null else json.optString(key).takeIf { it.isNotBlank() }
            fun flag(key: String): Boolean? =
                if (json.isNull(key)) null else json.optBoolean(key)
            return GoalStickConfig(
                teamAbbr = text("team_abbr"),
                celebrationDelaySeconds = json.optInt("celebration_delay_seconds", 0),
                ipAddress = text("ip_address"),
                name = text("name"),
                wifiConfigured = flag("wifi_configured"),
                wifiSsid = text("wifi_ssid"),
                wifiChangeAllowed = flag("wifi_change_allowed")
            )
        }
    }
}

object TeamData {
    val teams = listOf(
        "ANA" to "Anaheim Ducks",
        "BOS" to "Boston Bruins",
        "BUF" to "Buffalo Sabres",
        "CGY" to "Calgary Flames",
        "CAR" to "Carolina Hurricanes",
        "CHI" to "Chicago Blackhawks",
        "COL" to "Colorado Avalanche",
        "CBJ" to "Columbus Blue Jackets",
        "DAL" to "Dallas Stars",
        "DET" to "Detroit Red Wings",
        "EDM" to "Edmonton Oilers",
        "FLA" to "Florida Panthers",
        "LAK" to "Los Angeles Kings",
        "MIN" to "Minnesota Wild",
        "MTL" to "Montreal Canadiens",
        "NSH" to "Nashville Predators",
        "NJD" to "New Jersey Devils",
        "NYI" to "New York Islanders",
        "NYR" to "New York Rangers",
        "OTT" to "Ottawa Senators",
        "PHI" to "Philadelphia Flyers",
        "PIT" to "Pittsburgh Penguins",
        "SEA" to "Seattle Kraken",
        "SJS" to "San Jose Sharks",
        "STL" to "St. Louis Blues",
        "TBL" to "Tampa Bay Lightning",
        "TOR" to "Toronto Maple Leafs",
        "UTA" to "Utah Mammoth",
        "VAN" to "Vancouver Canucks",
        "VGK" to "Vegas Golden Knights",
        "WSH" to "Washington Capitals",
        "WPG" to "Winnipeg Jets"
    )
}
