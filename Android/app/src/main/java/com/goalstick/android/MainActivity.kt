package com.goalstick.android

import android.Manifest
import android.content.ActivityNotFoundException
import android.content.DialogInterface
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.provider.Settings
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.ProgressBar
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.goalstick.android.bluetooth.BluetoothManager.ConnectionState
import com.goalstick.android.bluetooth.KnownStick
import com.goalstick.android.data.GoalStickConfig
import com.goalstick.android.data.StickReply
import com.goalstick.android.data.TeamData
import com.goalstick.android.data.WifiInput
import com.goalstick.android.ui.MainViewModel
import com.goalstick.android.ui.MainViewModel.Blocker
import com.goalstick.android.ui.MainViewModel.UiEvent
import com.goalstick.android.wifi.WifiHelper
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch

/**
 * The one screen of the app.
 *
 * It shows which GoalStick the app is talking to and one of three things
 * underneath: nothing (still looking), WiFi setup (the stick has no network
 * yet, and nothing else is offered until it does), or the everyday settings.
 * Finding and reconnecting to a stick is [MainViewModel]'s job; nothing here
 * asks the user to pick a device in order to reconnect.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var viewModel: MainViewModel
    private lateinit var wifiHelper: WifiHelper

    // Status
    private lateinit var statusText: TextView
    private lateinit var searchProgressBar: ProgressBar
    private lateinit var actionButton: Button

    // WiFi setup (a stick with no network)
    private lateinit var setupLayout: View
    private lateinit var setupTitle: TextView
    private lateinit var setupMessage: TextView
    private lateinit var setupSsidLayout: TextInputLayout
    private lateinit var setupSsidInput: TextInputEditText
    private lateinit var setupPasswordLayout: TextInputLayout
    private lateinit var setupPasswordInput: TextInputEditText
    private lateinit var setupConnectButton: Button
    private lateinit var setupProgressBar: ProgressBar
    private lateinit var setupTestButton: Button

    // Everyday settings
    private lateinit var configLayout: View
    private lateinit var wifiSummaryText: TextView
    private lateinit var changeWifiButton: Button
    private lateinit var teamSpinner: Spinner
    private lateinit var delaySeekBar: SeekBar
    private lateinit var delayValueText: TextView
    private lateinit var saveButton: Button
    private lateinit var puckDropButton: Button
    private lateinit var testGoalButton: Button
    private lateinit var configProgressBar: ProgressBar

    private var permissionsAsked = false
    /** True from sending WiFi details until the stick has answered. */
    private var wifiInFlight = false
    private var setupSsidRequested = false
    /** Team and delay as last shown from the stick, so a refresh does not undo the user's edits. */
    private var shownTeam: String? = null
    private var shownDelay: Int? = null

    private var offerDialog: AlertDialog? = null
    private var switcherDialog: AlertDialog? = null
    private var pairedDialog: AlertDialog? = null
    private var wifiDialog: AlertDialog? = null
    private var wifiDialogJob: Job? = null
    private var wifiDialogPasswordLayout: TextInputLayout? = null

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) {
        viewModel.poke()
        render()
        if (!requiredBluetoothPermissions().all { hasPermission(it) }) {
            Toast.makeText(this, R.string.toast_bt_permissions, Toast.LENGTH_LONG).show()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        viewModel = ViewModelProvider(this)[MainViewModel::class.java]
        wifiHelper = WifiHelper(this)

        setupViews()
        setupTeamSpinner()
        observeViewModel()
    }

    override fun onStart() {
        super.onStart()
        if (!permissionsAsked && !requiredBluetoothPermissions().all { hasPermission(it) }) {
            permissionsAsked = true
            requestPermissions()
        }
        // From here the view model finds the stick and stays connected to it
        viewModel.start()
    }

    override fun onStop() {
        super.onStop()
        if (!isChangingConfigurations) viewModel.stop()
    }

    override fun onDestroy() {
        // dismiss(), not cancel(): what they were asking is still open and
        // is shown again by the recreated activity
        wifiDialogJob?.cancel()
        listOf(offerDialog, switcherDialog, pairedDialog, wifiDialog).forEach {
            it?.setOnDismissListener(null)
            it?.dismiss()
        }
        super.onDestroy()
    }

    // ------------------------------------------------------------------
    // Setup
    // ------------------------------------------------------------------

    private fun setupViews() {
        statusText = findViewById(R.id.statusText)
        searchProgressBar = findViewById(R.id.searchProgressBar)
        actionButton = findViewById(R.id.actionButton)

        setupLayout = findViewById(R.id.setupLayout)
        setupTitle = findViewById(R.id.setupTitle)
        setupMessage = findViewById(R.id.setupMessage)
        setupSsidLayout = findViewById(R.id.setupSsidLayout)
        setupSsidInput = findViewById(R.id.setupSsidInput)
        setupPasswordLayout = findViewById(R.id.setupPasswordLayout)
        setupPasswordInput = findViewById(R.id.setupPasswordInput)
        setupConnectButton = findViewById(R.id.setupConnectButton)
        setupProgressBar = findViewById(R.id.setupProgressBar)
        setupTestButton = findViewById(R.id.setupTestButton)

        configLayout = findViewById(R.id.configLayout)
        wifiSummaryText = findViewById(R.id.wifiSummaryText)
        changeWifiButton = findViewById(R.id.changeWifiButton)
        teamSpinner = findViewById(R.id.teamSpinner)
        delaySeekBar = findViewById(R.id.delaySeekBar)
        delayValueText = findViewById(R.id.delayValueText)
        saveButton = findViewById(R.id.saveButton)
        puckDropButton = findViewById(R.id.puckDropButton)
        testGoalButton = findViewById(R.id.testGoalButton)
        configProgressBar = findViewById(R.id.configProgressBar)

        statusText.setOnClickListener {
            if (viewModel.knownSticks.value.sticks.isNotEmpty()) showSwitcher()
        }
        actionButton.setOnClickListener {
            if (viewModel.blocker.value == Blocker.NO_PERMISSION) requestPermissions() else viewModel.scanForSticks()
        }

        setupConnectButton.setOnClickListener {
            submitWifi(setupSsidLayout, setupSsidInput, setupPasswordLayout, setupPasswordInput)
        }
        setupTestButton.setOnClickListener { viewModel.sendTestGoal() }
        findViewById<Button>(R.id.setupSwitchButton).setOnClickListener { showSwitcher() }

        changeWifiButton.setOnClickListener { showWifiDialog() }
        saveButton.setOnClickListener { saveSettings() }
        testGoalButton.setOnClickListener { viewModel.sendTestGoal() }
        // The time of the tap itself, not of whenever the message gets sent
        puckDropButton.setOnClickListener { viewModel.puckDropped(SystemClock.elapsedRealtime()) }

        delaySeekBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                delayValueText.text = getString(R.string.delay_value, progress)
            }
            override fun onStartTrackingTouch(seekBar: SeekBar?) {}
            override fun onStopTrackingTouch(seekBar: SeekBar?) {}
        })
    }

    private fun setupTeamSpinner() {
        val teamNames = TeamData.teams.map { "${it.first} - ${it.second}" }
        val adapter = ArrayAdapter(this, R.layout.spinner_item, teamNames)
        adapter.setDropDownViewResource(R.layout.spinner_dropdown_item)
        teamSpinner.adapter = adapter
    }

    // ------------------------------------------------------------------
    // Observers
    // ------------------------------------------------------------------

    private fun observeViewModel() {
        val bt = viewModel.bluetoothManager
        val everything: List<Flow<Any?>> = listOf(
            bt.connectionState, bt.scanning, viewModel.knownSticks, viewModel.activeStick,
            viewModel.searched, viewModel.blocker, viewModel.busy, viewModel.unreachable
        )
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                everything.forEach { flow -> launch { flow.collect { render() } } }
                launch {
                    viewModel.currentConfig.collect { config ->
                        renderConfig(config)
                        render()
                    }
                }
                launch { viewModel.events.collect { event -> onEvent(event) } }
                launch {
                    viewModel.offer.collect { sticks ->
                        if (sticks.isEmpty()) {
                            offerDialog?.dismiss()
                        } else if (offerDialog?.isShowing != true) {
                            showOffer(sticks)
                        }
                    }
                }
                launch {
                    viewModel.pairedInSettings.collect { stick ->
                        if (stick != null && pairedDialog?.isShowing != true) showPairedWarning(stick)
                    }
                }
            }
        }
    }

    private fun onEvent(event: UiEvent) {
        when (event) {
            is UiEvent.Info -> toast(event.message)
            is UiEvent.Error -> {
                wifiInFlight = false
                when (event.reply) {
                    StickReply.NEEDS_BUTTON -> toast(getString(R.string.toast_needs_button))
                    StickReply.JOIN_FAILED -> {
                        val message = getString(R.string.toast_join_failed)
                        setupPasswordLayout.error = message
                        wifiDialogPasswordLayout?.error = message
                        toast(message)
                    }
                    StickReply.TOO_FAST -> toast(getString(R.string.toast_too_fast))
                    StickReply.NO_PERIOD_START -> toast(getString(R.string.toast_no_period_start))
                    StickReply.TAP_TOO_OLD -> toast(getString(R.string.toast_tap_too_old))
                    StickReply.NEEDS_UPDATE -> toast(getString(R.string.toast_needs_update))
                    StickReply.OTHER -> toast(event.message)
                }
                render()
            }
            UiEvent.WifiSaved -> {
                wifiInFlight = false
                setupPasswordInput.text = null
                wifiDialog?.dismiss()
                toast(getString(R.string.toast_wifi_saved))
                render()
            }
            UiEvent.SettingsSaved -> toast(getString(R.string.toast_settings_saved))
            is UiEvent.DelaySynced -> {
                // Also when the slider had been moved and not saved
                shownDelay = event.seconds
                delaySeekBar.progress = event.seconds.coerceIn(0, delaySeekBar.max)
                toast(getString(R.string.toast_delay_synced, event.seconds))
            }
            UiEvent.NothingNewFound -> toast(getString(R.string.toast_nothing_new))
            UiEvent.ScanFailed -> toast(getString(R.string.toast_scan_failed))
        }
    }

    private fun toast(message: String) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }

    // ------------------------------------------------------------------
    // Rendering
    // ------------------------------------------------------------------

    private fun stickName(): String =
        viewModel.activeStick.value?.name
            ?: viewModel.knownSticks.value.preferred()?.name
            ?: getString(R.string.default_stick_name)

    /** Redraw everything that depends on the connection. Cheap, and called on any change. */
    private fun render() {
        val bt = viewModel.bluetoothManager
        val state = bt.connectionState.value
        val connected = state is ConnectionState.Connected
        val known = viewModel.knownSticks.value
        val scanning = bt.scanning.value
        val searched = viewModel.searched.value
        val blocker = viewModel.blocker.value
        val busy = viewModel.busy.value
        val config = viewModel.currentConfig.value
        val name = stickName()
        // After a round of failed attempts, further ones are not announced one by one
        val connecting = state is ConnectionState.Connecting && !viewModel.unreachable.value

        // --- which stick, and whether we have it ---
        val headline = when {
            blocker == Blocker.NO_BLUETOOTH -> getString(R.string.status_no_bluetooth)
            blocker == Blocker.NO_PERMISSION -> getString(R.string.status_no_permission)
            blocker == Blocker.BLUETOOTH_OFF -> getString(R.string.status_bluetooth_off)
            connected -> getString(R.string.status_connected_to, name)
            connecting -> getString(R.string.status_connecting_to, name)
            scanning && known.sticks.isEmpty() -> getString(R.string.status_searching)
            known.sticks.size == 1 -> getString(R.string.status_looking_for, known.sticks.single().name)
            known.sticks.isNotEmpty() -> getString(R.string.status_looking_for_any)
            searched -> getString(R.string.status_none_found)
            else -> getString(R.string.status_searching)
        }
        val canSwitch = known.sticks.isNotEmpty()
        val lookingForKnown = blocker == Blocker.NONE && !connected && canSwitch && !connecting
        statusText.text = buildString {
            append(if (canSwitch) getString(R.string.status_switch_hint, headline) else headline)
            if (lookingForKnown) {
                append("\n")
                append(getString(if (known.sticks.size == 1) R.string.status_power_hint else R.string.status_power_hint_any))
            }
        }
        statusText.isClickable = canSwitch

        val nothingFound = blocker == Blocker.NONE && !connected && !canSwitch && !scanning && searched
        // Also while connected, when the user asked to look for another stick
        val working = scanning || (!connected && !nothingFound)
        searchProgressBar.visibility = if (blocker == Blocker.NONE && working) View.VISIBLE else View.GONE
        when {
            blocker == Blocker.NO_PERMISSION -> {
                actionButton.setText(R.string.button_allow_bluetooth)
                actionButton.visibility = View.VISIBLE
            }
            nothingFound -> {
                actionButton.setText(R.string.button_scan_again)
                actionButton.visibility = View.VISIBLE
            }
            else -> actionButton.visibility = View.GONE
        }

        // --- what can be done with it ---
        val needsWifi = connected && config?.needsWifiSetup == true
        val ready = connected && config != null && !config.needsWifiSetup
        setupLayout.visibility = if (needsWifi) View.VISIBLE else View.GONE
        configLayout.visibility = if (ready) View.VISIBLE else View.GONE

        val joining = busy && wifiInFlight
        setupTitle.text = getString(R.string.setup_title, name)
        setupMessage.setText(if (joining) R.string.setup_joining else R.string.setup_message)
        setupSsidInput.isEnabled = !busy
        setupPasswordInput.isEnabled = !busy
        setupConnectButton.isEnabled = !busy
        setupTestButton.isEnabled = !busy
        setupProgressBar.visibility = if (busy) View.VISIBLE else View.GONE
        if (needsWifi && !setupSsidRequested) {
            // Most people want the stick on the network their phone is on
            setupSsidRequested = true
            wifiHelper.requestCurrentSsid { ssid ->
                if (ssid != null && setupSsidInput.text.isNullOrEmpty()) setupSsidInput.setText(ssid)
            }
        }

        changeWifiButton.isEnabled = !busy
        saveButton.isEnabled = !busy
        puckDropButton.isEnabled = !busy
        testGoalButton.isEnabled = !busy
        configProgressBar.visibility = if (busy) View.VISIBLE else View.GONE
    }

    /** Show what the stick reported. Team and delay are only moved when the stick's values changed. */
    private fun renderConfig(config: GoalStickConfig?) {
        if (config == null) {
            shownTeam = null
            shownDelay = null
            return
        }
        if (config.teamAbbr != null && config.teamAbbr != shownTeam) {
            shownTeam = config.teamAbbr
            val teamIndex = TeamData.teams.indexOfFirst { it.first == config.teamAbbr }
            if (teamIndex >= 0) teamSpinner.setSelection(teamIndex)
        }
        if (config.celebrationDelaySeconds != shownDelay) {
            shownDelay = config.celebrationDelaySeconds
            delaySeekBar.progress = config.celebrationDelaySeconds.coerceIn(0, delaySeekBar.max)
            delayValueText.text = getString(R.string.delay_value, delaySeekBar.progress)
        }
        val ssid = config.wifiSsid
        val ip = config.ipAddress
        wifiSummaryText.text = when {
            ssid != null && ip != null -> getString(R.string.wifi_summary, ssid, ip)
            ssid != null -> getString(R.string.wifi_summary_offline, ssid)
            ip != null -> getString(R.string.wifi_summary_unnamed, ip)
            else -> getString(R.string.wifi_summary_none)
        }
    }

    // ------------------------------------------------------------------
    // Permissions
    // ------------------------------------------------------------------

    private fun hasPermission(permission: String): Boolean =
        ActivityCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun requiredBluetoothPermissions(): Array<String> =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            arrayOf(Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT)
        } else {
            arrayOf(Manifest.permission.ACCESS_FINE_LOCATION)
        }

    private fun requestPermissions() {
        // Location is what lets the app fill in the phone's WiFi network name
        // and, before Android 12, what Bluetooth scanning itself needs. Ask
        // for everything in one dialog.
        val toRequest = (requiredBluetoothPermissions() + Manifest.permission.ACCESS_FINE_LOCATION)
            .distinct()
            .filterNot { hasPermission(it) }
        if (toRequest.isNotEmpty()) permissionLauncher.launch(toRequest.toTypedArray())
    }

    // ------------------------------------------------------------------
    // Actions
    // ------------------------------------------------------------------

    private fun saveSettings() {
        val selectedPosition = teamSpinner.selectedItemPosition
        if (selectedPosition !in TeamData.teams.indices) return
        viewModel.saveSettings(TeamData.teams[selectedPosition].first, delaySeekBar.progress)
    }

    /** Check the WiFi details in these fields and, if they can be sent, send them. */
    private fun submitWifi(
        ssidLayout: TextInputLayout, ssidInput: TextInputEditText,
        passwordLayout: TextInputLayout, passwordInput: TextInputEditText
    ) {
        val ssid = ssidInput.text?.toString()?.trim().orEmpty()
        val password = passwordInput.text?.toString().orEmpty()
        ssidLayout.error = null
        passwordLayout.error = null
        when (WifiInput.problemWith(ssid, password)) {
            WifiInput.Problem.NAME_MISSING -> ssidLayout.error = getString(R.string.error_ssid_required)
            WifiInput.Problem.NAME_TOO_LONG -> ssidLayout.error = getString(R.string.error_ssid_length)
            WifiInput.Problem.PASSWORD_LENGTH -> passwordLayout.error = getString(R.string.error_password_length)
            null -> {
                wifiInFlight = true
                viewModel.sendWifi(ssid, password)
                render()
            }
        }
    }

    // ------------------------------------------------------------------
    // Dialogs
    // ------------------------------------------------------------------

    /** A scan found a stick this phone has not used: ask before connecting to it. */
    private fun showOffer(sticks: List<KnownStick>) {
        val builder = MaterialAlertDialogBuilder(this)
            .setNegativeButton(R.string.offer_not_now) { _, _ -> viewModel.dismissOffer() }
            .setOnCancelListener { viewModel.dismissOffer() }
        if (sticks.size == 1) {
            val stick = sticks.single()
            builder.setTitle(getString(R.string.offer_one_title, stick.name))
                .setMessage(R.string.offer_one_message)
                .setPositiveButton(R.string.offer_connect) { _, _ -> viewModel.acceptOffer(stick) }
        } else {
            builder.setTitle(getString(R.string.offer_many_title, sticks.size))
                .setItems(sticks.map { it.name }.toTypedArray()) { _, which -> viewModel.acceptOffer(sticks[which]) }
        }
        offerDialog = builder.show()
    }

    /** The sticks this phone knows: tap to switch, press and hold to forget, or add one. */
    private fun showSwitcher() {
        if (switcherDialog?.isShowing == true) return
        val sticks = viewModel.knownSticks.value.sticks
        val connectedAddress = viewModel.activeStick.value?.address
            ?.takeIf { viewModel.bluetoothManager.isConnected() }
        val labels = sticks.map {
            if (it.address == connectedAddress) getString(R.string.switcher_connected, it.name) else it.name
        } + getString(R.string.switcher_add)

        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle(R.string.switcher_title)
            .setItems(labels.toTypedArray()) { _, which ->
                if (which < sticks.size) viewModel.useStick(sticks[which].address) else viewModel.scanForSticks()
            }
            .setNegativeButton(R.string.button_cancel, null)
            .create()
        dialog.setOnShowListener {
            val list = dialog.listView ?: return@setOnShowListener
            val pad = (16 * resources.displayMetrics.density).toInt()
            val hint = TextView(this).apply {
                setText(R.string.switcher_hint)
                textSize = 12f
                setPadding(pad + pad / 2, pad / 2, pad, 0)
            }
            list.addFooterView(hint, null, false)
            list.setOnItemLongClickListener { _, _, position, _ ->
                if (position < sticks.size) {
                    dialog.dismiss()
                    confirmForget(sticks[position])
                    true
                } else {
                    false
                }
            }
        }
        dialog.show()
        switcherDialog = dialog
    }

    private fun confirmForget(stick: KnownStick) {
        MaterialAlertDialogBuilder(this)
            .setTitle(getString(R.string.forget_title, stick.name))
            .setMessage(R.string.forget_message)
            .setPositiveButton(R.string.forget_confirm) { _, _ -> viewModel.forgetStick(stick.address) }
            .setNegativeButton(R.string.button_cancel, null)
            .show()
    }

    /** The stick was paired in the phone's Bluetooth settings; the app cannot connect until that is removed. */
    private fun showPairedWarning(stick: KnownStick) {
        pairedDialog = MaterialAlertDialogBuilder(this)
            .setTitle(getString(R.string.paired_title, stick.name))
            .setMessage(getString(R.string.paired_message, stick.name))
            .setPositiveButton(R.string.paired_open_settings) { _, _ ->
                try {
                    startActivity(Intent(Settings.ACTION_BLUETOOTH_SETTINGS))
                } catch (e: ActivityNotFoundException) {
                    // No such screen on this device; the message says what to do
                }
            }
            .setNegativeButton(R.string.paired_later, null)
            .setOnDismissListener { viewModel.pairedWarningShown() }
            .show()
    }

    /**
     * Change the WiFi of a stick that already has one. The stick only allows
     * that after its button has been held, so the dialog says so and waits:
     * the fields unlock when the stick reports it is ready.
     */
    private fun showWifiDialog() {
        if (wifiDialog?.isShowing == true) return
        val view = layoutInflater.inflate(R.layout.dialog_wifi, null)
        val hint: TextView = view.findViewById(R.id.wifiDialogHint)
        val ssidLayout: TextInputLayout = view.findViewById(R.id.wifiDialogSsidLayout)
        val ssidInput: TextInputEditText = view.findViewById(R.id.wifiDialogSsidInput)
        val passwordLayout: TextInputLayout = view.findViewById(R.id.wifiDialogPasswordLayout)
        val passwordInput: TextInputEditText = view.findViewById(R.id.wifiDialogPasswordInput)
        val progress: ProgressBar = view.findViewById(R.id.wifiDialogProgress)

        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle(R.string.wifi_dialog_title)
            .setView(view)
            // Listeners are set below so a tap does not close the dialog
            .setPositiveButton(R.string.wifi_dialog_confirm, null)
            .setNegativeButton(R.string.button_cancel, null)
            .create()

        val bt = viewModel.bluetoothManager
        dialog.setOnShowListener {
            val confirm = dialog.getButton(DialogInterface.BUTTON_POSITIVE)
            confirm.setOnClickListener { submitWifi(ssidLayout, ssidInput, passwordLayout, passwordInput) }

            wifiDialogJob = lifecycleScope.launch {
                launch {
                    // Sticks on current code always allow a change. One on older code
                    // says no until its button has been held: keep asking it.
                    var first = true
                    while (true) {
                        val config = viewModel.currentConfig.value
                        if (first || config == null || config.wifiNeedsButton) viewModel.refreshQuietly()
                        first = false
                        delay(2_000)
                    }
                }
                combine(bt.connectionState, viewModel.currentConfig, viewModel.busy) { state, config, busy ->
                    Triple(state is ConnectionState.Connected, config, busy)
                }.collect { (connected, config, busy) ->
                    val unlocked = connected && config != null && !config.wifiNeedsButton
                    val joining = busy && wifiInFlight
                    hint.setText(
                        when {
                            joining -> R.string.setup_joining
                            !connected || config == null -> R.string.wifi_dialog_reconnecting
                            config.wifiNeedsButton -> R.string.wifi_dialog_hold_button
                            config.wifiChangeAllowed == null -> R.string.wifi_dialog_hold_button_unknown
                            else -> R.string.wifi_dialog_ready
                        }
                    )
                    val editable = unlocked && !busy
                    ssidInput.isEnabled = editable
                    passwordInput.isEnabled = editable
                    confirm.isEnabled = editable
                    progress.visibility = if (editable) View.GONE else View.VISIBLE
                }
            }
        }
        dialog.setOnDismissListener {
            wifiDialogJob?.cancel()
            wifiDialogJob = null
            wifiDialog = null
            wifiDialogPasswordLayout = null
        }

        // Most people want the network their phone is on; failing that, the stick's current one
        viewModel.currentConfig.value?.wifiSsid?.let { ssidInput.setText(it) }
        wifiHelper.requestCurrentSsid { ssid ->
            // ...unless the user has already typed something else
            val untouched = ssidInput.text.isNullOrEmpty() ||
                ssidInput.text.toString() == viewModel.currentConfig.value?.wifiSsid
            if (ssid != null && wifiDialog === dialog && untouched) ssidInput.setText(ssid)
        }

        wifiDialogPasswordLayout = passwordLayout
        wifiDialog = dialog
        dialog.show()
    }
}
