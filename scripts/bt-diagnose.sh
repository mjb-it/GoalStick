#!/bin/bash
#
# GoalStick Bluetooth diagnostics (read-only: changes nothing).
#
# Run on the Pi at the moment the app cannot find or talk to the stick:
#
#     sudo /opt/goalstick/scripts/bt-diagnose.sh
#
# Each section answers one question about one link in the chain between the
# phone and the Python service. The verdict lines at the end name the links
# that are broken.

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root (sudo)"
    exit 1
fi

CHANNEL=1
PROBLEMS=()

section() { echo; echo "=== $1 ==="; }
problem() { PROBLEMS+=("$1"); }

section "1. Is the GoalStick service running, and in which mode?"
systemctl is-active goalstick.service || problem "goalstick.service is not active"
systemctl show goalstick.service -p ActiveEnterTimestamp -p NRestarts -p StatusText
if journalctl -u goalstick.service -b --no-pager 2>/dev/null | grep -q "WiFi not configured"; then
    echo "NOTE: the service started without WiFi (magenta blink). It listens for the app"
    echo "      all the same, and accepts a first network from it without the button."
fi

section "2. Is bluetoothd running with --compat (needed to publish the serial port record)?"
BTD_PID="$(pidof bluetoothd || true)"
if [ -z "$BTD_PID" ]; then
    echo "bluetoothd is not running"
    problem "bluetoothd is not running"
else
    BTD_CMD="$(tr '\0' ' ' < "/proc/$BTD_PID/cmdline")"
    echo "$BTD_CMD"
    case " $BTD_CMD " in
        *" --compat "* | *" -C "*) ;;
        *) problem "bluetoothd runs without --compat: the app's first connection attempt (by service record) will fail" ;;
    esac
fi
echo "--- drop-in:"
cat /etc/systemd/system/bluetooth.service.d/goalstick-compat.conf 2>/dev/null || echo "(no goalstick-compat.conf drop-in)"

section "3. Is the adapter up, connectable (PSCAN) and discoverable (ISCAN)?"
HCI="$(hciconfig hci0 2>&1)"
echo "$HCI"
echo "$HCI" | grep -q "UP RUNNING" || problem "adapter hci0 is not up"
echo "$HCI" | grep -q "PSCAN" || problem "adapter is not connectable (no PSCAN): no phone can connect"
echo "$HCI" | grep -q "ISCAN" || problem "adapter is not discoverable (no ISCAN): a scan in the app will not find the stick; a phone that remembers it can still connect"

section "4. What does BlueZ think (discoverable timeout, LE, pairable)?"
SHOW="$(bluetoothctl show 2>&1)"
echo "$SHOW" | grep -E "Controller|Name|Alias|Powered|Discoverable|Pairable" || echo "$SHOW"
ALIAS="$(echo "$SHOW" | sed -n 's/^[[:space:]]*Alias: *//p' | head -n 1)"
case "$ALIAS" in
    GoalStick*) ;;
    *) problem "the stick shows as '$ALIAS', not GoalStick-XXXX: the app recognises a new stick by that name" ;;
esac
if echo "$SHOW" | grep -qE "^[[:space:]]*Pairable: yes"; then
    problem "the adapter accepts pairing: a phone paired from Android's Bluetooth settings is later locked out"
fi
TIMEOUT="$(echo "$SHOW" | sed -n 's/.*DiscoverableTimeout: *\(0x[0-9a-fA-F]*\).*/\1/p' | head -n 1)"
if [ -n "$TIMEOUT" ] && [ "$((TIMEOUT))" -ne 0 ]; then
    problem "DiscoverableTimeout is $((TIMEOUT))s: BlueZ stops being discoverable that long after the service starts"
fi
echo "--- LE must be off (see README: LE makes Android drop the link):"
echo | btmgmt info 2>/dev/null | grep -E "current settings" || echo "(btmgmt gave no answer)"
if echo | btmgmt info 2>/dev/null | grep "current settings" | grep -qw "le"; then
    problem "LE is enabled on the adapter: Android drops bond-free connections"
fi
echo "--- /etc/bluetooth/main.conf (non-comment lines):"
grep -vE '^\s*(#|$)' /etc/bluetooth/main.conf 2>/dev/null || echo "(none)"

section "5. Is a phone bonded? (it must not be: the app never bonds)"
BONDED="$(bluetoothctl devices Paired 2>/dev/null)"
if [ -n "$BONDED" ]; then
    echo "$BONDED"
    problem "a phone is bonded to the stick (paired from Android's Bluetooth settings): restart goalstick.service to clear it, and 'Forget' the stick on the phone"
else
    echo "(none - good)"
fi

section "6. Is the serial port record published on channel $CHANNEL?"
SDP="$(sdptool browse local 2>&1)"
if echo "$SDP" | grep -q "Serial Port"; then
    echo "$SDP" | grep -A12 "Service Name: Serial Port" | grep -E "Service Name|Channel"
    COUNT="$(echo "$SDP" | grep -c "Service Name: Serial Port")"
    [ "$COUNT" -gt 1 ] && echo "NOTE: $COUNT Serial Port records are registered"
else
    echo "$SDP" | head -n 5
    problem "no Serial Port record is published: the app must fall back to connecting on channel $CHANNEL directly"
fi

section "7. Is the service listening on RFCOMM channel $CHANNEL, and is a client connected?"
if command -v ss > /dev/null; then
    ss -A bluetooth 2>/dev/null | head -n 20 || true
fi
SVC_PID="$(systemctl show goalstick.service -p MainPID --value)"
if [ -n "$SVC_PID" ] && [ "$SVC_PID" != "0" ]; then
    echo "service PID $SVC_PID threads:"
    for t in /proc/"$SVC_PID"/task/*/comm; do cat "$t"; done 2>/dev/null | sort | uniq -c
fi
echo "--- open links:"
hcitool con 2>/dev/null || true

section "8. What did the service log about Bluetooth recently?"
journalctl -u goalstick.service -b --no-pager 2>/dev/null \
    | grep -iE "bluetooth|BT server|pairing|paired|sdptool|hci0|client" | tail -n 40

section "9. What did bluetoothd log recently?"
journalctl -u bluetooth.service -b --no-pager 2>/dev/null | tail -n 15

echo
echo "=== Verdict ==="
if [ "${#PROBLEMS[@]}" -eq 0 ]; then
    echo "Nothing wrong found on the Pi side. If the app still fails, the phone's log is next:"
    echo "  adb logcat -s BluetoothManager bt_btif bluetooth"
else
    for p in "${PROBLEMS[@]}"; do
        echo "PROBLEM: $p"
    done
fi
