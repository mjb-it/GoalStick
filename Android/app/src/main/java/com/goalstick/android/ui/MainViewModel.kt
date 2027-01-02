package com.goalstick.android.ui

import android.app.Application
import android.content.Context
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.goalstick.android.bluetooth.BluetoothManager
import com.goalstick.android.bluetooth.BluetoothManager.ConnectionState
import com.goalstick.android.bluetooth.KnownStick
import com.goalstick.android.bluetooth.KnownSticks
import com.goalstick.android.bluetooth.PuckDrop
import com.goalstick.android.data.GoalStickConfig
import com.goalstick.android.data.StickReply
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Keeps the app connected to a GoalStick while it is on screen.
 *
 * The user never picks a device from a list to reconnect: the sticks this
 * phone has used are remembered ([KnownSticks]) and [runSession] connects to
 * one of them by itself, again and again for as long as the app is open and
 * not connected. A scan is only for finding a stick the phone has not used.
 */
class MainViewModel(application: Application) : AndroidViewModel(application) {

    companion object {
        private const val PREFS = "goalstick"
        private const val PREF_KNOWN = "known_sticks"
        /** The single address remembered by versions before the list. */
        private const val PREF_LEGACY_LAST = "last_device_address"

        /** Pause between rounds of connection attempts. */
        private const val RETRY_MS = 5_000L
        /** After a new stick shows up in a scan, how long to wait for a second one. */
        private const val SCAN_GRACE_MS = 2_500L
        /** Android's own scan lasts about 12 s; this is the backstop. */
        private const val SCAN_MAX_MS = 20_000L
    }

    val bluetoothManager = BluetoothManager(application)
    private val prefs = application.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** One-shot messages for the UI. A SharedFlow so repeats are delivered. */
    sealed class UiEvent {
        data class Info(val message: String) : UiEvent()
        data class Error(val message: String, val reply: StickReply = StickReply.OTHER) : UiEvent()
        /** The stick joined the network it was just given. */
        object WifiSaved : UiEvent()
        object SettingsSaved : UiEvent()
        /** A "Puck dropped" tap set the TV delay to this many seconds. */
        data class DelaySynced(val seconds: Int) : UiEvent()
        /** A scan the user asked for found no stick the phone does not already know. */
        object NothingNewFound : UiEvent()
        object ScanFailed : UiEvent()
    }

    /** What stops the app from using Bluetooth at all, if anything. */
    enum class Blocker { NONE, NO_BLUETOOTH, NO_PERMISSION, BLUETOOTH_OFF }

    private val _events = MutableSharedFlow<UiEvent>(extraBufferCapacity = 8)
    val events: SharedFlow<UiEvent> = _events.asSharedFlow()

    /** True while a request the user asked for is in flight; the UI disables buttons. */
    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy.asStateFlow()

    private val _currentConfig = MutableStateFlow<GoalStickConfig?>(null)
    val currentConfig: StateFlow<GoalStickConfig?> = _currentConfig.asStateFlow()

    private val _knownSticks = MutableStateFlow(
        KnownSticks.decode(prefs.getString(PREF_KNOWN, null), prefs.getString(PREF_LEGACY_LAST, null))
    )
    val knownSticks: StateFlow<KnownSticks> = _knownSticks.asStateFlow()

    /** The stick the app is connected to, connecting to, or looking for. */
    private val _activeStick = MutableStateFlow(_knownSticks.value.preferred())
    val activeStick: StateFlow<KnownStick?> = _activeStick.asStateFlow()

    /** Sticks a scan found that this phone has not used; the UI asks about them. */
    private val _offer = MutableStateFlow<List<KnownStick>>(emptyList())
    val offer: StateFlow<List<KnownStick>> = _offer.asStateFlow()

    /** True once a scan has finished, so "nothing found" can be told from "still looking". */
    private val _searched = MutableStateFlow(false)
    val searched: StateFlow<Boolean> = _searched.asStateFlow()

    /**
     * A stick that is paired in the phone's Bluetooth settings, which blocks
     * the app from connecting to it. State, not an event: it can arise
     * before the screen is listening.
     */
    private val _pairedInSettings = MutableStateFlow<KnownStick?>(null)
    val pairedInSettings: StateFlow<KnownStick?> = _pairedInSettings.asStateFlow()

    fun pairedWarningShown() {
        _pairedInSettings.value = null
    }

    /**
     * True once every known stick has been tried without success. From then
     * on the screen says "looking for" steadily instead of announcing each
     * attempt as "connecting".
     */
    private val _unreachable = MutableStateFlow(false)
    val unreachable: StateFlow<Boolean> = _unreachable.asStateFlow()

    private val _blocker = MutableStateFlow(Blocker.NONE)
    val blocker: StateFlow<Blocker> = _blocker.asStateFlow()

    private var session: Job? = null
    private val wake = Channel<Unit>(Channel.CONFLATED)
    /** The session scans by itself once per app start, when no known stick answers. */
    private var autoScanDone = false
    /** Bumped whenever the user changes which stick to use, to abandon attempts in progress. */
    private var choice = 0
    private val declined = mutableSetOf<String>()
    private val warnedPaired = mutableSetOf<String>()

    // ------------------------------------------------------------------
    // Known sticks
    // ------------------------------------------------------------------

    private fun updateKnown(change: (KnownSticks) -> KnownSticks) {
        val updated = change(_knownSticks.value)
        if (updated == _knownSticks.value) return
        _knownSticks.value = updated
        prefs.edit().putString(PREF_KNOWN, updated.encode()).remove(PREF_LEGACY_LAST).apply()
    }

    /** The user picked a stick in the switcher. */
    fun useStick(address: String) {
        val stick = _knownSticks.value.sticks.firstOrNull { it.address.equals(address, ignoreCase = true) } ?: return
        updateKnown { it.markUsed(stick.address) }
        if (_activeStick.value?.address == stick.address && bluetoothManager.isConnected()) return
        switchTo(stick)
    }

    /** The user said yes to a stick a scan found. */
    fun acceptOffer(stick: KnownStick) {
        _offer.value = emptyList()
        updateKnown { it.remember(stick.address, stick.name) }
        switchTo(_knownSticks.value.preferred())
    }

    /** The user said "not now" to what a scan found. */
    fun dismissOffer() {
        declined += _offer.value.map { it.address }
        _offer.value = emptyList()
        wake.trySend(Unit)
    }

    fun forgetStick(address: String) {
        val wasActive = _activeStick.value?.address.equals(address, ignoreCase = true)
        updateKnown { it.forget(address) }
        declined += address.uppercase()
        if (_knownSticks.value.sticks.isEmpty()) {
            autoScanDone = false
            _searched.value = false
        }
        if (wasActive) switchTo(_knownSticks.value.preferred())
    }

    private fun switchTo(stick: KnownStick?) {
        choice++
        _unreachable.value = false
        _currentConfig.value = null
        _activeStick.value = stick
        bluetoothManager.disconnect()
        wake.trySend(Unit)
    }

    // ------------------------------------------------------------------
    // Staying connected
    // ------------------------------------------------------------------

    /** Call when the app comes on screen. */
    fun start() {
        if (session?.isActive == true) return
        session = viewModelScope.launch { runSession() }
    }

    /** Call when the app leaves the screen. The link is left to the stick's idle timeout. */
    fun stop() {
        session?.cancel()
        session = null
        bluetoothManager.stopDiscovery()
    }

    /** Something the session is waiting on may have changed (a permission was granted, say). */
    fun poke() {
        wake.trySend(Unit)
    }

    private suspend fun pause(ms: Long) {
        withTimeoutOrNull(ms) { wake.receive() }
    }

    private suspend fun runSession() {
        val bt = bluetoothManager
        if (!bt.isBluetoothSupported()) {
            _blocker.value = Blocker.NO_BLUETOOTH
            return
        }
        // Back on screen: what is shown may be old, and the stick may have
        // hung up while the app was away (the request reconnects if so).
        var returning = true
        while (true) {
            _blocker.value = when {
                !bt.hasBluetoothPermissions() -> Blocker.NO_PERMISSION
                !bt.isBluetoothEnabled() -> Blocker.BLUETOOTH_OFF
                else -> Blocker.NONE
            }
            when {
                _blocker.value != Blocker.NONE -> pause(2_000)
                bt.isConnected() -> {
                    if (returning || _currentConfig.value == null) refreshConfig()
                    returning = false
                    // Sleep until the link is reported lost (or the user switches stick)
                    bt.connectionState.first { it !is ConnectionState.Connected }
                }
                _offer.value.isNotEmpty() || bt.scanning.value -> pause(500)
                else -> {
                    returning = false   // connecting fetches the stick's state anyway
                    if (!connectToAKnownStick()) {
                        if (!autoScanDone) {
                            autoScanDone = true
                            scan(userAsked = false)
                        }
                        if (_offer.value.isEmpty()) pause(RETRY_MS)
                    }
                }
            }
        }
    }

    /** Try the stick used last, then the others. True once one is connected. */
    private suspend fun connectToAKnownStick(): Boolean {
        val bt = bluetoothManager
        val started = choice
        for (stick in _knownSticks.value.connectOrder()) {
            if (bt.isPairedInSettings(stick.address) && warnedPaired.add(stick.address)) {
                _pairedInSettings.value = stick
            }
            if (_activeStick.value?.address != stick.address) _currentConfig.value = null
            _activeStick.value = stick

            val connected = bt.connect(stick.address)
            if (choice != started) {
                // The user picked another stick while this attempt was running
                if (connected) bt.disconnect()
                return false
            }
            if (connected) {
                _unreachable.value = false
                updateKnown { it.markUsed(stick.address) }
                refreshConfig()
                return true
            }
        }
        _activeStick.value = _knownSticks.value.preferred()
        _unreachable.value = _knownSticks.value.sticks.isNotEmpty()
        return false
    }

    // ------------------------------------------------------------------
    // Finding a stick this phone has not used
    // ------------------------------------------------------------------

    /** The user asked to look for sticks ("Scan again", "Add another stick"). */
    fun scanForSticks() {
        declined.clear()
        viewModelScope.launch { scan(userAsked = true) }
    }

    private fun newSticks(): List<KnownStick> =
        _knownSticks.value.newSticks(bluetoothManager.discovered.value, declined)

    private suspend fun scan(userAsked: Boolean) {
        val bt = bluetoothManager
        if (bt.scanning.value) return
        if (!bt.startDiscovery()) {
            _searched.value = true
            if (userAsked) _events.emit(UiEvent.ScanFailed)
            return
        }
        try {
            withTimeoutOrNull(SCAN_MAX_MS) {
                coroutineScope {
                    // No need to sit through the whole scan once a stick has
                    // shown up; a moment longer catches a second one.
                    val early = launch {
                        bt.discovered.first { newSticks().isNotEmpty() }
                        delay(SCAN_GRACE_MS)
                        bt.stopDiscovery()
                    }
                    bt.scanning.first { !it }
                    early.cancel()
                }
            }
        } finally {
            bt.stopDiscovery()
        }
        _searched.value = true
        val found = newSticks()
        if (found.isNotEmpty()) {
            _offer.value = found
        } else if (userAsked) {
            _events.emit(UiEvent.NothingNewFound)
        }
    }

    // ------------------------------------------------------------------
    // Requests
    // ------------------------------------------------------------------

    private fun act(block: suspend () -> Unit) {
        if (_busy.value) return
        viewModelScope.launch {
            _busy.value = true
            try {
                block()
            } finally {
                _busy.value = false
            }
        }
    }

    private suspend fun failed(result: BluetoothManager.CommandResult, fallback: String) {
        _events.emit(UiEvent.Error(result.message ?: fallback, StickReply.of(result.message)))
    }

    fun saveSettings(teamAbbr: String, celebrationDelaySeconds: Int) = act {
        val result = bluetoothManager.saveSettings(teamAbbr, celebrationDelaySeconds)
        if (result.ok) {
            _events.emit(UiEvent.SettingsSaved)
            refreshConfig()
        } else {
            failed(result, "Could not save the settings")
        }
    }

    fun sendWifi(ssid: String, password: String) = act {
        val result = bluetoothManager.sendWifi(ssid, password)
        if (result.ok) {
            refreshConfig()
            _events.emit(UiEvent.WifiSaved)
        } else {
            failed(result, "Could not set up WiFi")
        }
    }

    /**
     * The user saw a period start on their TV at [tappedAtMs]
     * (SystemClock.elapsedRealtime, taken at the tap).
     */
    fun puckDropped(tappedAtMs: Long) = act {
        val result = bluetoothManager.sendPuckDrop(tappedAtMs)
        val seconds = PuckDrop.delayFrom(result.json)
        if (result.ok && seconds != null) {
            refreshConfig()
            _events.emit(UiEvent.DelaySynced(seconds))
        } else {
            failed(result, "Could not set the delay")
        }
    }

    fun sendTestGoal() = act {
        val result = bluetoothManager.sendTestGoal()
        if (!result.ok) failed(result, "Could not run the test")
    }

    /**
     * Ask the stick for its state again without showing progress or errors;
     * used while the WiFi dialog waits for a stick on older code, which
     * unlocks WiFi changes only after its button has been held.
     */
    fun refreshQuietly() {
        if (_busy.value || !bluetoothManager.isConnected()) return
        viewModelScope.launch { refreshConfig() }
    }

    private suspend fun refreshConfig() {
        val config = bluetoothManager.getConfig() ?: return
        _currentConfig.value = config
        // The stick knows its own name best (the phone may have an old one cached).
        val active = _activeStick.value
        if (active != null && config.name != null && config.name != active.name) {
            updateKnown { known ->
                if (known.knows(active.address)) known.remember(active.address, config.name) else known
            }
            _activeStick.value = active.copy(name = config.name)
        }
    }

    override fun onCleared() {
        super.onCleared()
        bluetoothManager.close()
    }
}
