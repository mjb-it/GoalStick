# GoalStick Python Service

Python service for monitoring NHL games and triggering LED celebrations on a Raspberry Pi.

## Features

- Monitors NHL API for live game scores
- Triggers LED celebration when your team scores
- Bluetooth configuration via Android app
- Auto-updates code and system security patches
- Factory reset via 10-second button hold

## Hardware Requirements

- Raspberry Pi Zero 2W (or any Pi with WiFi/Bluetooth)
- ESP32 for LED control (connected via UART)
- Momentary push button (for pairing/reset)
- WS2812B LED strip

## Wiring

### Pi Zero 2W → ESP32

| Pi Zero 2W Pin | Function | ESP32 Pin |
|----------------|----------|-----------|
| GPIO 14 (TXD)  | UART TX  | GPIO 16 (RX2) |
| GPIO 15 (RXD)  | UART RX  | GPIO 17 (TX2) |
| GPIO 27        | Reset    | EN |
| GND            | Ground   | GND |
| 5V             | Power    | VIN |

### ESP32 → LED Strip

| ESP32 Pin | Function | LED Strip |
|-----------|----------|-----------|
| GPIO 4    | Data     | DIN |
| GND       | Ground   | GND |
| VIN (5V)  | Power    | 5V (or external PSU for long strips) |

### Button (factory reset)

| Pi Zero 2W Pin | Function |
|----------------|----------|
| GPIO 17        | Button (one side) |
| GND            | Button (other side) |

- **Hold 10 seconds, then let go**: factory reset (clears WiFi, Bluetooth,
  config). The strip blinks yellow from 5 seconds as a warning and red from
  10 seconds; the reset starts when the button is let go while it is red.
- Letting go while it is yellow does nothing, and so does holding on for
  30 seconds or more.
- A button that is already down when the service starts is ignored until it
  has been let go once.

The button does nothing else. Connecting the app and changing WiFi do not
need it.

### Status Indicator (via LED Strip)

The LED strip is used for status indication. No separate status LED needed.

**LED Strip States** (off during normal operation):

| Color | Pattern | Meaning |
|-------|---------|---------|
| Off | - | Normal operation |
| Yellow | Solid | Booting |
| Magenta | Slow blink | WiFi not configured - open the app, it asks for the network |
| Yellow | Fast blink | Button held 5 seconds - keep holding to factory reset, let go to cancel |
| Red | Fast blink (button held) | Button held 10 seconds - letting go wipes the stick |
| Cyan | Slow blink | Updating |
| Red | Solid | Error |
| Red | Fast blink | No network connectivity (after two failed checks in a row, a minute apart) |

Status colours use the firmware's solid-colour command (`S:RRGGBB`). An ESP32
still running firmware from before that command existed is detected (it does
not answer the version query `V`) and is driven with the celebration command
instead, at a slower blink so its serial buffer cannot overflow.

## Installation

### Option 1: Pre-Built Image (Easiest)

Use the first-boot script to create a ready-to-distribute image:

1. Flash **Raspberry Pi OS Lite 64-bit** with Raspberry Pi Imager
2. In imager settings (⚙️), configure:
   - Enable SSH
   - Set hostname to `goalstick`
   - Configure your WiFi (temporary, will be wiped)
   - Set username/password
3. After flashing, mount the boot partition and copy the setup script:
   ```bash
   cp scripts/firstboot-setup.sh /Volumes/bootfs/firstboot-setup.sh
   ```
4. Edit `/Volumes/bootfs/cmdline.txt` and add to the **end of the existing line**:
   ```
    systemd.run=/boot/firmware/firstboot-setup.sh systemd.run_success_action=reboot
   ```
5. Eject and boot the Pi
6. Wait ~10 minutes for setup to complete (LED will be yellow, then cyan during update)
7. Pi will reboot with **WiFi wiped** - use the Android app to configure

> **Note**: The first-boot script wipes all WiFi credentials after installation,
> making the image safe to distribute without exposing your network password.

### Option 2: Manual Installation

#### Prerequisites

Install system dependencies (required for D-Bus and GPIO):

```bash
sudo apt-get update
sudo apt-get install -y python3-gi python3-dbus bluetooth bluez
```

Enable UART for ESP32 communication:

```bash
# Add to /boot/firmware/config.txt:
echo "enable_uart=1" | sudo tee -a /boot/firmware/config.txt
sudo reboot
```

Enable Bluetooth compatibility mode for SPP. Use a drop-in rather than editing
`/lib/systemd/system/bluetooth.service`: package upgrades replace that file
and the flag would be lost (`make deploy` and the service itself install the
same drop-in if it is missing):

```bash
sudo mkdir -p /etc/systemd/system/bluetooth.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd --compat\n' \
  | sudo tee /etc/systemd/system/bluetooth.service.d/goalstick-compat.conf
sudo systemctl daemon-reload
sudo systemctl restart bluetooth
```

Disable Bluetooth audio plugins (prevents Android from treating GoalStick as a headset):

```bash
sudo tee -a /etc/bluetooth/main.conf << 'EOF'

# Disable audio plugins - GoalStick is not an audio device
[General]
DisablePlugins = a2dp,avrcp
EOF
sudo systemctl restart bluetooth
```

#### Quick Deploy (Production)

Clone and deploy to `/opt/goalstick`:

```bash
git clone https://github.com/mjb-it/GoalStick.git ~/GoalStick
cd ~/GoalStick
make deploy
```

This will:
1. Copy files to `/opt/goalstick`
2. Create virtual environment with system packages
3. Install Python dependencies
4. Set up and start the systemd service

### Development Install

For development on the Pi:

```bash
git clone https://github.com/mjb-it/GoalStick.git ~/GoalStick
cd ~/GoalStick
python3 -m venv .venv --system-site-packages
source .venv/bin/activate
pip install -e "PythonSrc[dev]"
make service-install
```

## Configuration

Configuration is stored in `/etc/goalstick/config.json`:

```json
{
  "team_abbr": "WSH"
}
```

Configure via the Android app or manually edit the file.

## Service Management

```bash
# Check status
make service-status

# View logs
make service-logs

# Restart service
sudo systemctl restart goalstick

# Stop service
sudo systemctl stop goalstick

# Uninstall service
make service-uninstall
```

## File Locations

| Path | Description |
|------|-------------|
| `/opt/goalstick` | Application code (production) |
| `/etc/goalstick/config.json` | Configuration file (written atomically) |
| `/etc/goalstick/network_watchdog.json` | Network watchdog reboot counter |
| `/etc/goalstick/update_state.json` | Update bookkeeping: last check, last system upgrade, update awaiting confirmation, commit that was rolled back |
| `/etc/goalstick/update-allowed-signers` | Optional: SSH keys allowed to sign updates |
| `/etc/NetworkManager/system-connections/goalstick-wifi-*.nmconnection` | WiFi profile written during pairing (mode 0600) |
| `/etc/systemd/system/bluetooth.service.d/goalstick-compat.conf` | Keeps `bluetoothd --compat` across bluez upgrades |
| `/var/log/goalstick/goalstick.log` | Log file (rotates weekly) |

## Manual Usage

For testing without the service:

```bash
cd /opt/goalstick/PythonSrc
source ../.venv/bin/activate

# Normal operation (monitors games)
python main.py

# Specify team
python main.py --team WSH


# Show current team
python main.py --show-team
```

## Auto-Updates

The service automatically:
- **Once a day** (at the 8 AM check, or at the first start of the day):
  fast-forwards to the tracked upstream branch and reinstalls the package.
  A check that could not reach the remote is retried at the next cycle
  instead of counting as "nothing new".
- **Once a week**: runs `apt-get upgrade`. It is postponed when today's game
  starts within 3 hours, runs in its own systemd unit so a restart of the
  GoalStick service cannot kill dpkg half-way, and starts with
  `dpkg --configure -a` to finish a run that was interrupted anyway. The
  network watchdog does not reboot while either kind of update is running.

To keep a stick on exactly what it has (while working on it, say), put
updates on hold. Neither kind runs while the file exists:

```bash
sudo touch /etc/goalstick/hold-updates   # hold
sudo rm /etc/goalstick/hold-updates      # resume
```

Rollback:
- After an update the service must stay up for 5 minutes before the update
  counts as good. Until then every service start is counted
  (`update_guard.py`, run from `ExecStartPre` and again at the top of
  `main.py`). On the third start without a confirmation the checkout is put
  back on the previous commit, the package is reinstalled, and the bad commit
  is remembered so it is not installed again; the next newer commit is.
- If `pip install` fails during an update, the checkout is reset to the
  commit it came from straight away.
- The guard uses only the standard library and the system Python, so it
  still runs when the application code or the virtualenv is what broke.
- The installed systemd unit is compared with `goalstick.service` in the
  checkout at every start and after every update, and replaced when they
  differ (after `systemd-analyze verify`).

Safeguards:
- Updates are only taken from an `https://` remote and only when upstream is a
  pure fast-forward of the installed commit. Diverged history is refused.
- Optionally, every update can be required to carry a valid SSH commit
  signature. Create `/etc/goalstick/update-allowed-signers` in git's
  allowed-signers format and sign your commits:

  ```bash
  # On the Pi
  echo "you@example.com ssh-ed25519 AAAA...your-public-key" | sudo tee /etc/goalstick/update-allowed-signers

  # On your development machine
  git config gpg.format ssh
  git config user.signingkey ~/.ssh/id_ed25519.pub
  git config commit.gpgsign true
  ```

  While the file is absent, updates are applied unsigned (the default).

## Reliability Behaviour

- **systemd watchdog**: the service pings systemd every 20s from a dedicated
  thread in every mode (normal, waiting for WiFi, pairing), but only while
  the scheduler loop has reported in during the last 5 minutes. A hung
  process, or a hung scheduler inside a live process, is restarted.
- **Restarts never give up**: the unit has no start limit
  (`StartLimitIntervalSec=0`), so repeated failures cannot leave it in the
  `failed` state. A bad update is handled by the rollback described above.
- **Hardware watchdog**: `make deploy` sets `RuntimeWatchdogSec=15`, so the
  Pi's own watchdog resets the board if systemd stops responding.
- **Scheduler**: an unexpected error in the daily cycle is logged with a
  traceback and the cycle retries after 60s instead of exiting.
- **Clock**: at start the scheduler waits up to 90s for NTP (the Pi has no
  battery clock, so until then "today" may be the wrong day). Long sleeps are
  taken in chunks, and if the wall clock moves by more than 2 minutes
  against the monotonic clock the day is planned again. Button holds are
  timed with the monotonic clock.
- **Schedule lookups**: if the NHL schedule cannot be fetched, the lookup is
  retried (15s, doubling to 5 minutes) until it works. Only an answer that
  says there is no game is treated as "no game today".
- **Live game**: scores are polled every 2s. The first successful poll only
  records the score, so a restart in the middle of a game does not replay
  goals that were already scored. Failed polls back off up to 30s, and
  monitoring ends 6 hours after the scheduled start whatever the API says.
- **Goal timing**: the feed shows a goal 10-45s after it was scored, by a
  different amount every time (the NHL rebuilds it about every 15s and its
  CDN holds each copy for up to 20s). So a celebration is not timed from
  when the stick notices the new score. `game_clock.py` keeps the game-clock
  readings from the feed and works out when the goal was really scored; the
  lights fire at that moment plus the TV delay, plus 3s (early would spoil
  the goal, late does not). A goal that cannot be placed on the clock
  (no reading in that run of the clock, a shootout) is assumed to be only
  10s old, the least the feed ever takes, so those lights come 10-20s late
  and never early. With a TV delay of 0 the lights fire at once.
- **TV delay** (`celebration_delay_seconds`, 0-180) is how far the TV is
  behind the live game. Streams are usually 30-60s behind. A TV less than
  about 30s behind sees the goal before the feed posts it; the lights are
  then late and no setting can help.
- **Fresh feed**: during a game the play-by-play is fetched with a unique
  query string, which the CDN passes through, so clock readings are about
  2s old, not up to 20s. After 5 failures in a row, while the cached request
  still works, the cached request is used for the rest of the game.
- **Around puck drop** (scheduled start to 30 minutes after) the stick
  checks every 2s, not every 30s, so it sees the clock running in the
  opening seconds and can place the period start.
- The celebration wait runs on a timer; polling continues during it, so a
  second goal inside the wait is not missed.
- **Team change** in the app takes effect immediately: the day is planned
  again for the new team.
- **Game states**: `OVER`/`FINAL`/`OFF` and postponed/suspended/cancelled games
  (`gameScheduleState` of `PPD`/`SUSP`/`CNCL`) end monitoring immediately.
- **Bluetooth listener**: if the listening socket fails (adapter reset,
  bluetoothd restarted by an upgrade) it is rebuilt after 5s, for as long as
  the service runs. Every 5 minutes an idle listener checks that the adapter
  is still up and discoverable and sets it up again if not. A client that
  sends malformed or deeply nested JSON loses its connection; the listener
  carries on.
- **WiFi changes** are tried before they replace anything: the new profile
  is written beside the current one and activated, and the old profile is
  removed only once the new one has connected. A wrong password leaves the
  stick on the network it had.
- **Factory reset** happens only when the button is let go after a 10s
  hold: a button stuck down never resets, one already down at start is
  ignored, and a hold of 30s or more backs out.
- **Network watchdog**: after 5 minutes offline the WiFi interface is
  restarted; after 15 minutes the Pi reboots, at most 3 times in a row
  without connectivity returning. Connectivity is probed with ping and a TCP
  connect to the NHL API so ICMP-blocking networks are not misdetected. The
  LED strip blinks red while offline. One failed check is not shown: the
  first check after power-on often runs before WiFi has connected.
- **Config writes** go to a temp file and are renamed into place, so power
  loss cannot truncate `config.json`.

## Bluetooth Protocol

The Android app talks to the Pi over RFCOMM (SPP, channel 1) using one JSON
object per message, newline-terminated. Bare back-to-back objects without a
newline are also accepted for older app versions. Responses are always a
JSON object followed by `
` with `"status": "ok"` or
`"status": "error"` plus `"message"`.

| Type | Direction | Notes |
|------|-----------|-------|
| `ping` | app → Pi | Replies `{"status":"ok","type":"pong"}` |
| `get_config` | app → Pi | Returns `name`, `team_abbr`, `celebration_delay_seconds`, `ip_address`, `wifi_configured`, `wifi_ssid`, `wifi_change_allowed` |
| `test_goal` | app → Pi | Fires a celebration; rate-limited to one per 3s |
| `config` | app → Pi | `team_abbr`, `celebration_delay_seconds`, and `wifi_ssid`/`wifi_password` to set or change the network |
| `puck_drop` | app → Pi | `age_ms`: how long ago the user tapped "Puck dropped" (0-60000). The stick sets the TV delay to the tap time minus the real start of the period and returns it as `celebration_delay_seconds`. Replies `no recent period start` and changes nothing when that is not 0-180s |

Validation on the Pi: team abbreviations must be 2-3 letters and present in
`team_colors.json`; delays are clamped to 0-180s; SSIDs must be 1-32 bytes
with no control characters; passphrases must be 8-63 printable ASCII
characters or a 64-hex PSK. Messages over 4 KB or non-UTF-8 data close the
connection.

One server speaks this protocol. It is always on, also before WiFi is set
up, and accepts every command, a WiFi change included. There is no pairing
mode: any phone in Bluetooth range can change a stick's team, delay and
WiFi network. The WiFi password is never sent back.

`wifi_change_allowed` in `get_config` is always true. It is still reported
because the app keeps its WiFi fields locked while a stick reports false,
which sticks on older code do until their button is held.

Each stick names itself `GoalStick-XXXX` (the last four characters of its
Bluetooth address) every time it starts listening, whatever its hostname.
The app recognises a stick it has never seen by that name, and remembers
sticks by address after that.

The stick never accepts a pairing (`bluetoothctl pairable off`), and every
start of the listener removes any that exist. The app does not pair: its
connection asks for no bonding, which the kernel accepts regardless. What is
refused is a pairing started from Android's Bluetooth settings. Such a
pairing leaves a key on both sides, and once one side loses it the
controller rejects that phone ("incorrect PIN or passkey") before the server
ever sees it.

The RFCOMM socket uses `BT_SECURITY_LOW` to match the app's insecure socket;
on a headless Pi Just Works pairing is the only workable option. See the
module docstring in `StickCheck/bluetooth_server.py`.

The adapter runs classic (BR/EDR) only. Android completes a *non-bonding*
Just Works pairing to encrypt the insecure link; if LE is enabled the Linux
kernel then sends a BR/EDR SMP pairing request (cross-transport key
derivation), which Android treats as a bonding attempt and drops the link
before RFCOMM is up. The service runs `btmgmt le off` whenever it brings the
adapter up, and `make deploy` writes `ControllerMode = bredr` to
`/etc/bluetooth/main.conf`.

## Read-Only Filesystem (Optional)

For production devices, you can enable a read-only root filesystem to protect the SD card from corruption due to power loss:

```bash
make deploy-readonly
sudo reboot
```

This sets up:
- **Overlay filesystem** - Root is read-only, changes go to RAM
- **Persistent storage** - Config, WiFi, and Bluetooth survive reboots. They
  live in a 64 MB ext4 image, `goalstick-persistent.img`, on the boot
  partition (which the overlay does not cover), mounted at `/persistent`
  and bind-mounted over the directories below
- **tmpfs logs** - Logs are in RAM (lost on reboot, but viewable via `journalctl`)

The script must be run with the overlay **off**; it refuses otherwise.

### Persistent Data Locations

| Data | Location | Mounted over |
|------|----------|--------------|
| GoalStick config and update state | `/persistent/goalstick/` | `/etc/goalstick` |
| Bluetooth adapter state | `/persistent/bluetooth/lib/` | `/var/lib/bluetooth` |
| WiFi profiles (NetworkManager) | `/persistent/NetworkManager/` | `/etc/NetworkManager/system-connections` |
| WiFi config (wpa_supplicant) | `/persistent/wpa_supplicant/` | `/etc/wpa_supplicant` |

If the image cannot be mounted the Pi still boots, on the settings that were
on the root filesystem when the script ran. `goalstick-status` says whether
persistent storage is mounted.

### Upgrading a device set up with the earlier script

The first version of `setup-readonly.sh` created `/persistent` as an ordinary
directory on the root filesystem. The overlay covers that directory too, so a
team or WiFi network chosen in the app was lost at the next reboot. To move
such a device to real persistent storage:

```bash
sudo overlayroot-chroot sh -c 'echo "overlayroot=\"\"" > /etc/overlayroot.conf'
sudo reboot
# after the reboot (overlay off):
cd /opt/goalstick && sudo scripts/setup-readonly.sh
sudo reboot
```

### Helper Commands

```bash
goalstick-status  # Check if overlay is active and persistent storage is mounted
goalstick-rw      # Turn the overlay off from the next boot, for manual changes
goalstick-ro      # Re-enable overlay after changes
```

With the overlay active, `/etc/overlayroot.conf` as you see it is a copy in
RAM; editing it does nothing. `goalstick-rw` changes the real file through
`overlayroot-chroot`.

### How Updates Work with Read-Only Root

When updates are available:
1. Service detects update, disables overlay (through `overlayroot-chroot`,
   leaving a marker in `/etc/goalstick`), reboots
2. On reboot (read-write mode), applies update, re-enables overlay, reboots
3. On final reboot, system is back to read-only with updates applied

The service reboots in step 1 only if the overlay really was turned off for
the next boot, and if it finds the marker while the overlay is still active
it stops trying instead of rebooting again. Weekly system package upgrades
are skipped while the overlay is active; to apply them, run `goalstick-rw`,
reboot, upgrade, then `goalstick-ro` and reboot.

## Troubleshooting

### Service won't start

```bash
# Check status and recent logs
sudo systemctl status goalstick
sudo journalctl -u goalstick -n 50

# Reset failed state
sudo systemctl reset-failed goalstick
sudo systemctl start goalstick
```

### Bluetooth pairing issues

Run the diagnostics at the moment it fails. It changes nothing; it checks
each link between the phone and the service (bluetoothd flags, adapter scan
modes, discoverable timeout, LE, stale bonds, the serial port record, the
listener, recent logs) and ends with a list of what is wrong:

```bash
sudo /opt/goalstick/scripts/bt-diagnose.sh
```

How the connection is meant to behave:

- The stick listens all the time and stays discoverable, with or without
  WiFi, so the app finds it and connects without the button. The app
  remembers every stick it has connected to and reconnects by itself.
- A stick without WiFi (magenta blink) takes its first network from the
  app, and the app can change the network later the same way. The button
  is not involved.
- The stick serves one phone at a time and hangs up on one that has been
  silent for 60 seconds. The app reopens the link on the next tap, so this is
  not visible; a second phone may have to wait up to a minute.
- The stick cannot be paired from Android's Bluetooth settings: it refuses,
  and removes any pairing left from before. If the phone still lists the
  stick as paired, the app says so; "Forget" it in the phone's Bluetooth
  settings, since Android will not connect while it holds a key the stick
  no longer has.

```bash
# Check Bluetooth status
sudo systemctl status bluetooth
bluetoothctl show

# Restart Bluetooth
sudo systemctl restart bluetooth
```

### ESP32 not responding

The service will attempt to reset the ESP32 automatically. Check wiring if issues persist.

## License

MIT
