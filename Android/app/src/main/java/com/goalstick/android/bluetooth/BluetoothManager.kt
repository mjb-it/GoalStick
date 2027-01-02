package com.goalstick.android.bluetooth

import android.Manifest
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothSocket
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.os.SystemClock
import android.util.Log
import androidx.core.app.ActivityCompat
import com.goalstick.android.data.GoalStickConfig
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.json.JSONException
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean

/**
 * RFCOMM client for the GoalStick Pi.
 *
 * Protocol: one JSON object per message, newline terminated, in both
 * directions. Older Pi firmware replied without a newline, so the reader also
 * accepts a bare JSON object once it parses. Requests are serialized with a
 * mutex so a config fetch and a button tap can never interleave on the wire.
 */
class BluetoothManager(private val context: Context) {

    companion object {
        private const val TAG = "BluetoothManager"
        val SPP_UUID: UUID = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB")

        /** Channel the Pi listens on; used when SDP lookup fails. */
        private const val FALLBACK_RFCOMM_CHANNEL = 1

        private const val REQUEST_TIMEOUT_MS = 15_000L

        /**
         * The Pi answers a WiFi change only after it has tried to join the
         * network (up to about a minute), and after a failure it first goes
         * back to the previous network.
         */
        private const val WIFI_REQUEST_TIMEOUT_MS = 150_000L
        private const val MAX_RESPONSE_BYTES = 16 * 1024

        const val UNREACHABLE_MESSAGE =
            "Couldn't reach the GoalStick. Make sure it is powered on and nearby."
    }

    /** Result of a request/response exchange. */
    data class CommandResult(val ok: Boolean, val message: String? = null, val json: JSONObject? = null)

    sealed class ConnectionState {
        object Disconnected : ConnectionState()
        object Connecting : ConnectionState()
        object Connected : ConnectionState()
        data class Error(val message: String) : ConnectionState()
    }

    private val bluetoothManager = context.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
    private val bluetoothAdapter: BluetoothAdapter? = bluetoothManager.adapter

    private var bluetoothSocket: BluetoothSocket? = null

    /** The stick this session is with; requests reopen the socket to it as needed. */
    @Volatile
    private var currentDevice: BluetoothDevice? = null
    private var outputStream: OutputStream? = null
    private var inputStream: InputStream? = null
    private val ioMutex = Mutex()
    private val pending = ByteArrayOutputStream()

    private val _connectionState = MutableStateFlow<ConnectionState>(ConnectionState.Disconnected)
    val connectionState: StateFlow<ConnectionState> = _connectionState.asStateFlow()

    /** True while the phone is scanning for nearby devices. */
    private val _scanning = MutableStateFlow(false)
    val scanning: StateFlow<Boolean> = _scanning.asStateFlow()

    /** Every named device the current (or last) scan has found. */
    private val _discovered = MutableStateFlow<List<KnownStick>>(emptyList())
    val discovered: StateFlow<List<KnownStick>> = _discovered.asStateFlow()

    private var receiverRegistered = false
    private val discoveryReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                BluetoothDevice.ACTION_FOUND -> {
                    @Suppress("DEPRECATION")
                    val device: BluetoothDevice =
                        intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE) ?: return
                    // The name in the broadcast is the one just heard over
                    // the air; device.name may be a stale cached one.
                    val name = intent.getStringExtra(BluetoothDevice.EXTRA_NAME) ?: nameOf(device)
                    if (name.isNullOrBlank()) return
                    val found = KnownStick(device.address.uppercase(), name)
                    _discovered.value = _discovered.value.filter { it.address != found.address } + found
                }
                BluetoothAdapter.ACTION_DISCOVERY_FINISHED -> _scanning.value = false
            }
        }
    }

    // ------------------------------------------------------------------
    // Adapter state and permissions
    // ------------------------------------------------------------------

    fun isBluetoothSupported(): Boolean = bluetoothAdapter != null

    fun isBluetoothEnabled(): Boolean = bluetoothAdapter?.isEnabled == true

    fun isConnected(): Boolean = _connectionState.value is ConnectionState.Connected

    private fun hasPermission(permission: String): Boolean =
        ActivityCompat.checkSelfPermission(context, permission) == PackageManager.PERMISSION_GRANTED

    private fun hasConnectPermission(): Boolean =
        android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.S ||
            hasPermission(Manifest.permission.BLUETOOTH_CONNECT)

    private fun hasScanPermission(): Boolean =
        android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.S ||
            hasPermission(Manifest.permission.BLUETOOTH_SCAN)

    /** Device name, or null when unknown or not permitted. */
    fun nameOf(device: BluetoothDevice): String? =
        if (hasConnectPermission()) {
            try { device.name } catch (e: SecurityException) { null }
        } else null

    /** Can the app scan and connect, as far as Android's permissions go? */
    fun hasBluetoothPermissions(): Boolean = hasConnectPermission() && hasScanPermission()

    /**
     * Has this stick been paired from the phone's Bluetooth settings? The
     * app never pairs, and the stick throws such a pairing away, after
     * which Android refuses to connect until the phone forgets it too.
     */
    fun isPairedInSettings(address: String): Boolean {
        if (!hasConnectPermission()) return false
        return try {
            bluetoothAdapter?.getRemoteDevice(address)?.bondState == BluetoothDevice.BOND_BONDED
        } catch (e: IllegalArgumentException) {
            false
        } catch (e: SecurityException) {
            false
        }
    }

    // ------------------------------------------------------------------
    // Discovery
    // ------------------------------------------------------------------

    private fun registerReceiver() {
        if (receiverRegistered) return
        val filter = IntentFilter().apply {
            addAction(BluetoothDevice.ACTION_FOUND)
            addAction(BluetoothAdapter.ACTION_DISCOVERY_FINISHED)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            context.registerReceiver(discoveryReceiver, filter, Context.RECEIVER_EXPORTED)
        } else {
            context.registerReceiver(discoveryReceiver, filter)
        }
        receiverRegistered = true
    }

    /** Start a scan. Returns false if it could not be started. */
    fun startDiscovery(): Boolean {
        if (!hasScanPermission()) return false
        val adapter = bluetoothAdapter ?: return false
        registerReceiver()
        _discovered.value = emptyList()
        return try {
            if (adapter.isDiscovering) adapter.cancelDiscovery()
            val started = adapter.startDiscovery()
            _scanning.value = started
            started
        } catch (e: SecurityException) {
            false
        }
    }

    fun stopDiscovery() {
        _scanning.value = false
        if (!hasScanPermission()) return
        try {
            bluetoothAdapter?.cancelDiscovery()
        } catch (e: SecurityException) {
            // ignore
        }
    }

    /** Release everything; the manager is not used again. */
    fun close() {
        stopDiscovery()
        if (receiverRegistered) {
            try { context.unregisterReceiver(discoveryReceiver) } catch (e: IllegalArgumentException) { /* ignore */ }
            receiverRegistered = false
        }
        disconnect()
    }

    // ------------------------------------------------------------------
    // Connection
    // ------------------------------------------------------------------

    /**
     * Connect to the stick with this address. No scan and no pairing is
     * needed: the stick listens all the time and the link is not bonded.
     */
    suspend fun connect(address: String): Boolean = withContext(Dispatchers.IO) {
        if (!hasConnectPermission()) {
            _connectionState.value = ConnectionState.Error("Bluetooth permission not granted")
            return@withContext false
        }
        val device = try {
            bluetoothAdapter?.getRemoteDevice(address.uppercase())
        } catch (e: IllegalArgumentException) {
            null
        }
        if (device == null) {
            _connectionState.value = ConnectionState.Error(UNREACHABLE_MESSAGE)
            return@withContext false
        }

        // Under the same lock as requests, so a request never sees a
        // half-replaced socket.
        ioMutex.withLock {
            _connectionState.value = ConnectionState.Connecting
            stopDiscovery()     // a scan in progress makes connecting slow and flaky
            closeSocket()

            val socket = openSocket(device)
            if (socket == null) {
                currentDevice = null
                _connectionState.value = ConnectionState.Error(UNREACHABLE_MESSAGE)
                return@withLock false
            }

            bluetoothSocket = socket
            outputStream = socket.outputStream
            inputStream = socket.inputStream
            pending.reset()
            currentDevice = device
            _connectionState.value = ConnectionState.Connected
            true
        }
    }

    /**
     * Try the SDP-based socket first; if the Pi's SDP record is missing (sdptool
     * failed) fall back to the well-known channel.
     */
    private fun openSocket(device: BluetoothDevice): BluetoothSocket? {
        try {
            val socket = device.createInsecureRfcommSocketToServiceRecord(SPP_UUID)
            socket.connect()
            return socket
        } catch (e: Exception) {
            Log.w(TAG, "SDP connect failed: ${e.message}")
        }

        try {
            val method = device.javaClass.getMethod("createInsecureRfcommSocket", Int::class.javaPrimitiveType)
            val socket = method.invoke(device, FALLBACK_RFCOMM_CHANNEL) as BluetoothSocket
            socket.connect()
            Log.i(TAG, "Connected via fallback channel $FALLBACK_RFCOMM_CHANNEL")
            return socket
        } catch (e: Exception) {
            Log.e(TAG, "Fallback connect failed: ${e.message}")
        }
        return null
    }

    private fun closeSocket() {
        try { inputStream?.close() } catch (e: IOException) { /* ignore */ }
        try { outputStream?.close() } catch (e: IOException) { /* ignore */ }
        try { bluetoothSocket?.close() } catch (e: IOException) { /* ignore */ }
        inputStream = null
        outputStream = null
        bluetoothSocket = null
        pending.reset()
    }

    fun disconnect() {
        currentDevice = null
        closeSocket()
        _connectionState.value = ConnectionState.Disconnected
    }

    private fun connectionLost(reason: String) {
        currentDevice = null
        closeSocket()
        _connectionState.value = ConnectionState.Error(reason)
    }

    // ------------------------------------------------------------------
    // Request / response
    // ------------------------------------------------------------------

    /**
     * Send one request and wait for its answer.
     *
     * A link that the stick has closed in the meantime is reopened and the
     * request sent again (see [exchangeWithReconnect]); to the user the
     * connection simply stays up. [resendAfterSent] is false for requests
     * that must not reach the stick twice.
     */
    private suspend fun request(
        json: JSONObject,
        timeoutMs: Long = REQUEST_TIMEOUT_MS,
        resendAfterSent: Boolean = true
    ): CommandResult = request({ json }, timeoutMs, resendAfterSent)

    /**
     * As above, for a request whose content depends on when it is sent:
     * [build] is called for each attempt, just before it is written.
     */
    private suspend fun request(
        build: () -> JSONObject,
        timeoutMs: Long = REQUEST_TIMEOUT_MS,
        resendAfterSent: Boolean = true
    ): CommandResult = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            if (currentDevice == null) {
                return@withLock CommandResult(false, "Not connected")
            }

            val outcome = exchangeWithReconnect(
                resendAfterSent = resendAfterSent,
                attempt = { exchangeOnce(build(), timeoutMs) },
                reconnect = { reopen() }
            )
            when (outcome) {
                is Attempt.Answered -> {
                    val status = outcome.value.optString("status")
                    val message = outcome.value.optString("message").takeIf { it.isNotBlank() }
                    CommandResult(status == "ok", message, outcome.value)
                }
                is Attempt.TimedOut -> {
                    connectionLost("GoalStick did not respond")
                    CommandResult(false, "GoalStick did not respond")
                }
                is Attempt.LinkLost -> {
                    connectionLost(UNREACHABLE_MESSAGE)
                    CommandResult(false, UNREACHABLE_MESSAGE)
                }
            }
        }
    }

    /** One write and one read on the current socket. */
    private suspend fun exchangeOnce(json: JSONObject, timeoutMs: Long): Attempt<JSONObject> {
        val out = outputStream
        val input = inputStream
        if (out == null || input == null) return Attempt.LinkLost(sent = false)

        try {
            out.write((json.toString() + "\n").toByteArray(Charsets.UTF_8))
            out.flush()
        } catch (e: IOException) {
            return Attempt.LinkLost(sent = false)
        }

        // A blocking socket read cannot be cancelled, so a coroutine
        // timeout around it never fires. Closing the socket is what
        // makes the read return.
        val timedOut = AtomicBoolean(false)
        val response = coroutineScope {
            val deadline = launch {
                delay(timeoutMs)
                timedOut.set(true)
                try { bluetoothSocket?.close() } catch (e: IOException) { /* ignore */ }
            }
            try {
                readResponse(input)
            } finally {
                deadline.cancel()
            }
        }
        val answer = response.json
        return when {
            answer != null -> Attempt.Answered(answer)
            timedOut.get() -> Attempt.TimedOut
            else -> Attempt.LinkLost(sent = true)
        }
    }

    /** Open a fresh socket to the stick we were connected to. */
    private fun reopen(): Boolean {
        val device = currentDevice ?: return false
        if (!hasConnectPermission()) return false
        Log.i(TAG, "GoalStick closed the link - reconnecting")
        closeSocket()
        val socket = openSocket(device) ?: return false
        bluetoothSocket = socket
        outputStream = socket.outputStream
        inputStream = socket.inputStream
        return true
    }

    /**
     * Read until a complete JSON object is available. Newline framing is
     * preferred; a bare object that parses is accepted for old firmware.
     */
    private fun readResponse(input: InputStream): CommandResult {
        val buffer = ByteArray(1024)
        while (true) {
            extractMessage()?.let { return it }

            val n = try {
                input.read(buffer)
            } catch (e: IOException) {
                return CommandResult(false, "Connection lost")
            }
            if (n < 0) return CommandResult(false, "GoalStick closed the connection")
            pending.write(buffer, 0, n)
            if (pending.size() > MAX_RESPONSE_BYTES) {
                return CommandResult(false, "Response too large")
            }
        }
    }

    private fun extractMessage(): CommandResult? {
        if (pending.size() == 0) return null
        val bytes = pending.toByteArray()
        val text = String(bytes, Charsets.UTF_8)

        val newline = text.indexOf('\n')
        if (newline >= 0) {
            val line = text.substring(0, newline).trim()
            val rest = text.substring(newline + 1)
            pending.reset()
            pending.write(rest.toByteArray(Charsets.UTF_8))
            if (line.isEmpty()) return extractMessage()
            return try {
                CommandResult(true, json = JSONObject(line))
            } catch (e: JSONException) {
                Log.w(TAG, "Ignoring non-JSON line from GoalStick")
                extractMessage()
            }
        }

        // No newline yet: legacy firmware sends a bare object.
        val trimmed = text.trim()
        if (trimmed.startsWith("{") && trimmed.endsWith("}")) {
            return try {
                val obj = JSONObject(trimmed)
                pending.reset()
                CommandResult(true, json = obj)
            } catch (e: JSONException) {
                null // incomplete, keep reading
            }
        }
        return null
    }

    // ------------------------------------------------------------------
    // Commands
    // ------------------------------------------------------------------

    suspend fun ping(): CommandResult = request(JSONObject().put("type", "ping"))

    /** Save the team and the celebration delay. Never touches WiFi. */
    suspend fun saveSettings(teamAbbr: String, celebrationDelaySeconds: Int): CommandResult =
        request(JSONObject().apply {
            put("type", "config")
            put("team_abbr", teamAbbr)
            put("celebration_delay_seconds", celebrationDelaySeconds)
        })

    /**
     * Put the stick on a WiFi network. The stick accepts this when it has no
     * network yet, or after its button has been held; it answers once it
     * has tried to join.
     */
    suspend fun sendWifi(ssid: String, password: String): CommandResult {
        // A WiFi change that may already have arrived is not sent twice:
        // the stick could be half-way through joining the network. So make
        // sure the link is live first, with a request that can be repeated.
        val probe = ping()
        if (!probe.ok) return probe
        return request(
            JSONObject().apply {
                put("type", "config")
                put("wifi_ssid", ssid)
                put("wifi_password", password)
            },
            timeoutMs = WIFI_REQUEST_TIMEOUT_MS,
            resendAfterSent = false
        )
    }

    suspend fun sendTestGoal(): CommandResult = request(JSONObject().put("type", "test_goal"))

    /**
     * Tell the stick a period started on the TV at [tappedAtMs]
     * (SystemClock.elapsedRealtime). It answers with the TV delay it set.
     */
    suspend fun sendPuckDrop(tappedAtMs: Long): CommandResult =
        request({ PuckDrop.message(tappedAtMs, SystemClock.elapsedRealtime()) })

    suspend fun getConfig(): GoalStickConfig? {
        val result = request(JSONObject().put("type", "get_config"))
        if (!result.ok) {
            Log.w(TAG, "get_config failed: ${result.message}")
            return null
        }
        val configJson = result.json?.optJSONObject("config") ?: return null
        return GoalStickConfig.fromJson(configJson)
    }
}
