"""
Bluetooth RFCOMM (SPP) server for the Android app.

`BluetoothCommandServer` runs whenever the service is up, before WiFi is set
up too. Through it the app reads the stick's state, sets team and TV delay,
fires a test celebration and sets or changes the WiFi network.

There is no pairing: the adapter refuses it (see `_set_scan_mode`), and
there is no pairing mode. The button on the stick is for factory reset only.

Wire protocol
-------------
Each message is one JSON object. Messages SHOULD be newline-terminated; the
server also accepts bare, back-to-back JSON objects for compatibility with
older app versions, and handles fragmentation across reads. Every response is
a JSON object followed by "\\n".

Request types: "ping", "get_config", "test_goal", "config".
Responses always carry "status": "ok" | "error" and, on error, "message".

Transport security
------------------
The sockets use BT_SECURITY_LOW to match the app's insecure RFCOMM socket:
on a headless device Just Works pairing is the only option, and bonding has
proven unreliable (see git history). Any phone in range can therefore send
every command, a WiFi change included; the server validates everything it
receives and never sends the WiFi password back.
"""

import json
import math
import logging
import socket
import re
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from .config_store import ConfigStore, normalize_team_abbr, clamp_delay, MAX_CELEBRATION_DELAY

# Bluetooth socket security levels (from Linux kernel bluetooth.h)
_SOL_BLUETOOTH = 274
_BT_SECURITY = 4
_BT_SECURITY_LOW = 1
_BT_SECURITY_LOW_OPT = struct.pack('BB', _BT_SECURITY_LOW, 0)

log = logging.getLogger(__name__)

# Bluetooth SPP UUID
SPP_UUID = "00001101-0000-1000-8000-00805F9B34FB"

# Protocol limits
MAX_MESSAGE_BYTES = 4096        # A single JSON message may not exceed this
RECV_CHUNK_BYTES = 1024
TEST_GOAL_MIN_INTERVAL = 3.0    # Seconds between test celebrations
MAX_MESSAGES_PER_CONNECTION = 200
MAX_TAP_AGE_MS = 60_000         # A "puck dropped" tap older than this is not believed


@dataclass
class ReceivedConfig:
    wifi_ssid: str
    wifi_password: str
    team_abbr: str


# ---------------------------------------------------------------------------
# Message framing
# ---------------------------------------------------------------------------

class FramingError(Exception):
    """The peer sent something that cannot be recovered from; drop the connection."""


class MessageFramer:
    """
    Accumulates bytes from a stream and yields complete JSON objects.

    Accepts newline-delimited JSON (preferred) and bare concatenated objects
    (legacy). Partial messages are buffered until complete. The buffer is
    capped so a misbehaving client cannot grow memory without bound.
    """

    def __init__(self, max_message_bytes: int = MAX_MESSAGE_BYTES):
        self._buf = bytearray()
        self._max = max_message_bytes
        self._decoder = json.JSONDecoder()

    def feed(self, chunk: bytes) -> List[dict]:
        self._buf.extend(chunk)
        messages: List[dict] = []

        while self._buf:
            try:
                text = bytes(self._buf).decode("utf-8")
            except UnicodeDecodeError as e:
                # A multi-byte character may be split across reads.
                if e.start >= len(self._buf) - 3:
                    break
                raise FramingError("invalid UTF-8") from e

            stripped = text.lstrip()
            if not stripped:
                self._buf.clear()
                break

            try:
                obj, end = self._decoder.raw_decode(stripped)
            except RecursionError as e:
                # Thousands of nested brackets. Never valid for this protocol.
                raise FramingError("message nested too deeply") from e
            except json.JSONDecodeError:
                newline = stripped.find("\n")
                if newline != -1:
                    # A complete line that is not JSON: discard it and go on.
                    log.warning("Discarding non-JSON line from client")
                    self._buf = bytearray(stripped[newline + 1:].encode("utf-8"))
                    continue
                if len(self._buf) > self._max:
                    raise FramingError("message exceeds maximum size")
                break  # incomplete; wait for more bytes

            self._buf = bytearray(stripped[end:].encode("utf-8"))
            if isinstance(obj, dict):
                messages.append(obj)
            else:
                log.warning(f"Ignoring non-object JSON message: {type(obj).__name__}")

        if len(self._buf) > self._max:
            raise FramingError("message exceeds maximum size")
        return messages


def encode_response(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Command handling (shared by both servers)
# ---------------------------------------------------------------------------

class CommandHandler:
    """
    Validates and executes app commands. Has no socket knowledge, so it is
    easy to unit test.
    """

    def __init__(self, led_controller=None, config_store: Optional[ConfigStore] = None,
                 on_config_received: Optional[Callable[[ReceivedConfig], None]] = None,
                 device_name: Optional[str] = None,
                 game_clock=None, monotonic: Callable[[], float] = time.monotonic):
        self.led_controller = led_controller
        self.config_store = config_store or ConfigStore()
        self.on_config_received = on_config_received
        self.device_name = device_name
        # Knows when the current period really started (game_clock.py)
        self.game_clock = game_clock
        self._monotonic = monotonic
        # True while a request is being handled (joining WiFi takes a while)
        self.busy = False
        # -inf, not 0: time.monotonic() may itself be only seconds old.
        self._last_test_goal = float("-inf")
        self.last_received_config: Optional[ReceivedConfig] = None

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _get_ip_address() -> Optional[str]:
        """Get the current IPv4 address of wlan0."""
        try:
            result = subprocess.run(
                ["ip", "-4", "addr", "show", "wlan0"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                for line in result.stdout.split('\n'):
                    if 'inet ' in line:
                        return line.strip().split()[1].split('/')[0]
        except Exception:
            pass
        return None

    def _current_config(self) -> dict:
        from . import wifi_config
        config = self.config_store.load()
        wifi = wifi_config.wifi_status()
        return {
            "name": self.device_name or stick_name(),
            "team_abbr": config.team_abbr,
            "celebration_delay_seconds": config.celebration_delay_seconds,
            "ip_address": self._get_ip_address(),
            # The app asks for WiFi first on a stick that has none.
            "wifi_configured": wifi.configured,
            "wifi_ssid": wifi.ssid,
            # Always true since the button stopped gating WiFi changes. Kept
            # because the app locks its WiFi fields while this is false.
            "wifi_change_allowed": True,
        }

    def _team_is_known(self, team: str) -> bool:
        """If team colors are loaded, the team must be one we can light up."""
        known = getattr(self.led_controller, "known_teams", None)
        if callable(known):
            teams = known()
            if teams:
                return team in teams
        return True

    @staticmethod
    def _error(message: str) -> dict:
        return {"status": "error", "message": message}

    # -- commands ---------------------------------------------------------

    def handle(self, message: dict) -> dict:
        msg_type = message.get("type")
        if not isinstance(msg_type, str):
            return self._error("missing type")

        handler = {
            "ping": self._handle_ping,
            "get_config": self._handle_get_config,
            "test_goal": self._handle_test_goal,
            "config": self._handle_config,
            "puck_drop": self._handle_puck_drop,
        }.get(msg_type)

        if handler is None:
            log.warning(f"Unknown message type: {msg_type!r}")
            return self._error("unknown type")

        self.busy = True
        try:
            return handler(message)
        except Exception as e:
            log.exception(f"Error handling {msg_type} message")
            return self._error(f"internal error: {type(e).__name__}")
        finally:
            self.busy = False

    def _handle_ping(self, _message: dict) -> dict:
        return {"status": "ok", "type": "pong"}

    def _handle_get_config(self, _message: dict) -> dict:
        return {"status": "ok", "config": self._current_config()}

    def _handle_test_goal(self, _message: dict) -> dict:
        now = time.monotonic()
        if now - self._last_test_goal < TEST_GOAL_MIN_INTERVAL:
            return self._error("too many test requests")
        self._last_test_goal = now

        if not self.led_controller:
            return self._error("LED controller unavailable")

        team = self.config_store.get_team()
        log.info(f"Triggering test goal celebration for {team}")
        if not self.led_controller.celebrate(team):
            return self._error("LED controller did not accept the command")
        return {"status": "ok"}

    def _handle_puck_drop(self, message: dict) -> dict:
        """
        The user tapped "Puck dropped" when a period started on their TV.
        The stick knows when that period really started, so the difference
        is how far the TV is behind the game: the celebration delay.

        `age_ms` is how long ago the tap was. Not a timestamp: the Pi has
        no battery clock, so the phone's clock and ours need not agree.
        """
        age_ms = message.get("age_ms")
        if (isinstance(age_ms, bool) or not isinstance(age_ms, (int, float))
                or not math.isfinite(age_ms) or not 0 <= age_ms <= MAX_TAP_AGE_MS):
            return self._error("invalid age_ms")

        tapped_at = self._monotonic() - age_ms / 1000.0
        started_at = self.game_clock.period_start() if self.game_clock is not None else None
        delay = round(tapped_at - started_at) if started_at is not None else None
        # Out of range means the tap does not belong to that period start
        # (or the TV is ahead of the feed, which no delay can fix).
        if delay is None or not 0 <= delay <= MAX_CELEBRATION_DELAY:
            log.info(f"Puck drop tap matches no period start (would be {delay}s)")
            return self._error("no recent period start")

        if not self.config_store.update(celebration_delay_seconds=delay):
            return self._error("failed to save configuration")
        log.info(f"Puck drop tap: TV is {delay}s behind the game")
        return {"status": "ok", "celebration_delay_seconds": delay}

    def _handle_config(self, message: dict) -> dict:
        # --- validate -----------------------------------------------------
        team_raw = message.get("team_abbr")
        team: Optional[str] = None
        if team_raw is not None:
            team = normalize_team_abbr(team_raw)
            if team is None:
                return self._error("invalid team_abbr")
            if not self._team_is_known(team):
                return self._error(f"unknown team {team}")

        delay_raw = message.get("celebration_delay_seconds")
        delay: Optional[int] = None
        if delay_raw is not None:
            if isinstance(delay_raw, bool) or not isinstance(delay_raw, (int, float, str)):
                return self._error("invalid celebration_delay_seconds")
            try:
                delay = clamp_delay(int(delay_raw))
            except (TypeError, ValueError):
                return self._error("invalid celebration_delay_seconds")

        ssid = message.get("wifi_ssid") or ""
        password = message.get("wifi_password") or ""
        if not (isinstance(ssid, str) and isinstance(password, str)):
            return self._error("invalid wifi credentials")
        # Older app versions always include the phone's current SSID even when
        # the user only wants to change the team. Treat WiFi as requested only
        # when a password was supplied.
        wants_wifi = bool(password)
        if ssid and not password:
            log.info("Ignoring wifi_ssid without a password")
        if wants_wifi and not ssid:
            return self._error("wifi_ssid is required with wifi_password")

        if wants_wifi:
            from .wifi_config import configure_wifi, validate_ssid, validate_passphrase, WifiValidationError
            try:
                validate_ssid(ssid)
                validate_passphrase(password)
            except WifiValidationError as e:
                return self._error(f"invalid wifi credentials: {e}")

        log.info(f"Received config - Team: {team}, Delay: {delay}, WiFi: {'yes' if wants_wifi else 'no'}")

        # --- apply (only once the whole message has been validated) --------
        if team is not None or delay is not None:
            if not self.config_store.update(team_abbr=team, celebration_delay_seconds=delay):
                return self._error("failed to save configuration")

        wifi_result = "skipped"
        if wants_wifi:
            if configure_wifi(ssid, password):
                log.info(f"WiFi configured for network: {ssid}")
                wifi_result = "ok"
            else:
                log.warning(f"Failed to configure WiFi for network: {ssid}")
                wifi_result = "failed"

        received = ReceivedConfig(
            wifi_ssid=ssid if wants_wifi else "",
            wifi_password=password if wants_wifi else "",
            team_abbr=team or self.config_store.get_team(),
        )
        self.last_received_config = received
        if self.on_config_received:
            try:
                self.on_config_received(received)
            except Exception:
                log.exception("Config callback failed")

        if wifi_result == "failed":
            return self._error("wifi configuration failed - check the network name and password")
        return {"status": "ok", "wifi": wifi_result}


# ---------------------------------------------------------------------------
# Adapter helpers (shared)
# ---------------------------------------------------------------------------

def _run_command(cmd: list, timeout: int = 10, input: Optional[str] = None) -> Tuple[bool, str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input)
        return result.returncode == 0, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        return False, "Command timed out"
    except Exception as e:
        return False, str(e)


def _ensure_adapter_up(attempts: int = 3) -> bool:
    """Unblock rfkill and bring hci0 up. Returns True if the adapter is running."""
    _run_command(["sudo", "rfkill", "unblock", "bluetooth"])
    time.sleep(0.5)
    for attempt in range(attempts):
        _run_command(["sudo", "hciconfig", "hci0", "up"])
        _run_command(["sudo", "bluetoothctl", "power", "on"])
        time.sleep(0.5)
        _, status = _run_command(["hciconfig", "hci0"])
        if "UP RUNNING" in status:
            log.info("Bluetooth adapter is up and running")
            # Classic only. With LE enabled the kernel answers the app's
            # non-bonding Just Works pairing with a BR/EDR SMP request
            # (cross-transport key derivation); Android treats that as a
            # bonding attempt and drops the link before RFCOMM comes up.
            # Runtime setting, so it is re-applied at every start. btmgmt
            # never exits when stdin is already at EOF (as under systemd);
            # a line on stdin makes it return at once (BlueZ 5.82).
            ok, output = _run_command(["sudo", "btmgmt", "le", "off"], input="\n")
            if not ok:
                log.warning(f"Could not disable LE: {output.strip()}")
            return True
        log.warning(f"Attempt {attempt + 1} to bring up hci0 failed, retrying...")
        time.sleep(1)
    log.error(f"Failed to bring up Bluetooth adapter after {attempts} attempts")
    return False


def _set_scan_mode(discoverable: bool) -> None:
    """piscan = connectable + discoverable; pscan = connectable only."""
    mode = "piscan" if discoverable else "pscan"
    ok, output = _run_command(["sudo", "hciconfig", "hci0", mode])
    if not ok:
        log.warning(f"hciconfig {mode} failed: {output.strip()}")
    if discoverable:
        # bluetoothd switches discoverable mode off again after
        # DiscoverableTimeout, 180 s by default; from then on only a phone
        # that already knows our address can connect. 0 = no timer. The
        # servers here turn discoverable off themselves when they are done.
        _run_command(["bluetoothctl", "discoverable-timeout", "0"])
    _run_command(["bluetoothctl", "discoverable", "on" if discoverable else "off"])
    # Never pairable. The app does not pair: its connection asks for no
    # bonding, which the kernel accepts regardless (hci_io_capa_request_evt).
    # What this refuses is a pairing started from the phone's Bluetooth
    # settings, whose stored key later locks that phone out ("incorrect PIN
    # or passkey") as soon as either side loses it.
    _run_command(["bluetoothctl", "pairable", "off"])


def _adapter_ready(discoverable: bool) -> bool:
    """True if hci0 is up and in the scan mode we set (bluetoothd restarts reset both)."""
    ok, status = _run_command(["hciconfig", "hci0"])
    if not ok or "UP RUNNING" not in status or "PSCAN" not in status:
        return False
    return "ISCAN" in status or not discoverable


STICK_NAME_PREFIX = "GoalStick"


def stick_name() -> str:
    """
    The name this stick shows to phones: GoalStick-XXXX, from the last four
    characters of its Bluetooth address. The app recognises a stick it has
    never seen by the prefix, and sticks made from one image (same hostname)
    still get different names.
    """
    address = _get_local_bluetooth_address()
    if not address:
        return STICK_NAME_PREFIX
    return f"{STICK_NAME_PREFIX}-{address.replace(':', '')[-4:].upper()}"


def _set_device_name(name: str) -> None:
    _run_command(["bluetoothctl", "system-alias", name])
    _run_command(["sudo", "hciconfig", "hci0", "name", name])


# Bluetooth device addresses: six colon-separated hex octets.
_BT_ADDR_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")


def clear_paired_devices() -> bool:
    """
    Remove every bonded device from the adapter.

    The app never bonds (insecure RFCOMM, BT_SECURITY_LOW), so bonds only
    appear when someone pairs the stick from the phone's Bluetooth settings.
    Once such a bond goes stale on the phone, the controller rejects that
    phone at the link layer ("incorrect PIN or passkey") before our socket
    ever sees it. Every listener start therefore begins from an empty bond list.

    Returns False if the bonded devices could not be listed.
    """
    # `paired-devices` was removed in BlueZ 5.65; `devices Paired` is what
    # the Pi's 5.82 accepts. Output lines are "Device <addr> <name>".
    ok, output = _run_command(["bluetoothctl", "devices", "Paired"])
    if not ok:
        log.warning(f"Could not list paired devices: {output.strip()}")
        return False
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "Device" and _BT_ADDR_RE.match(parts[1]):
            log.info(f"Removing stale bond for {parts[1]}")
            _run_command(["bluetoothctl", "remove", parts[1]])
    return True


def _get_local_bluetooth_address() -> Optional[str]:
    ok, output = _run_command(["hciconfig", "hci0"])
    if ok:
        for line in output.split('\n'):
            if 'BD Address:' in line:
                parts = line.split('BD Address:')
                if len(parts) > 1:
                    return parts[1].strip().split()[0]
    ok, output = _run_command(["bluetoothctl", "show"])
    if ok:
        for line in output.split('\n'):
            if line.startswith('Controller'):
                parts = line.split()
                if len(parts) >= 2:
                    return parts[1]
    return None


def _sdp_record_present(channel: int) -> bool:
    ok, output = _run_command(["sdptool", "browse", "local"])
    if not ok:
        return False
    # Records are separated by blank lines; ours names Serial Port and our channel.
    for record in output.split("\n\n"):
        if "Serial Port" in record and re.search(rf"Channel:\s*{channel}\b", record):
            return True
    return False


def _register_sdp_service(channel: int) -> None:
    # bluetoothd keeps every record it is given, so adding one at each start
    # piles up duplicates; a bluetoothd restart, on the other hand, loses it.
    if _sdp_record_present(channel):
        return
    ok, output = _run_command(["sudo", "sdptool", "add", "--channel", str(channel), "SP"])
    if ok:
        log.info(f"Registered SPP service on channel {channel}")
    else:
        log.warning(f"sdptool add failed (continuing): {output.strip()}")


def _create_server_socket(channel: int, accept_timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Accept insecure connections to match Android's
    # createInsecureRfcommSocketToServiceRecord (see module docstring).
    sock.setsockopt(_SOL_BLUETOOTH, _BT_SECURITY, _BT_SECURITY_LOW_OPT)
    sock.settimeout(accept_timeout)

    local_addr = _get_local_bluetooth_address()
    if not local_addr:
        sock.close()
        raise RuntimeError("Could not find local Bluetooth adapter address")

    log.info(f"Binding to Bluetooth address: {local_addr} channel {channel}")
    sock.bind((local_addr, channel))
    sock.listen(1)
    return sock


def _serve_client(client_socket: socket.socket, handler: CommandHandler,
                  idle_timeout: float, keep_running: Callable[[], bool]) -> None:
    """Read messages from one client until it disconnects, idles out, or misbehaves."""
    client_socket.settimeout(idle_timeout)
    framer = MessageFramer()
    handled = 0

    try:
        while keep_running():
            try:
                chunk = client_socket.recv(RECV_CHUNK_BYTES)
            except socket.timeout:
                log.info("Bluetooth client idle timeout")
                return
            if not chunk:
                return

            try:
                messages = framer.feed(chunk)
            except FramingError as e:
                log.warning(f"Dropping Bluetooth client: {e}")
                try:
                    client_socket.sendall(encode_response({"status": "error", "message": str(e)}))
                except OSError:
                    pass
                return

            for message in messages:
                handled += 1
                if handled > MAX_MESSAGES_PER_CONNECTION:
                    log.warning("Dropping Bluetooth client: too many messages")
                    return
                log.debug(f"Bluetooth message: {message.get('type')}")
                response = handler.handle(message)
                client_socket.sendall(encode_response(response))
    except (OSError, ConnectionError) as e:
        log.warning(f"Bluetooth client connection error: {e}")
    except Exception:
        # Whatever a client manages to trigger costs it its connection,
        # never the server.
        log.exception("Unexpected error serving Bluetooth client - dropping it")


# ---------------------------------------------------------------------------
# Background command server
# ---------------------------------------------------------------------------

class BluetoothCommandServer:
    """
    Background Bluetooth server that accepts commands from the Android app
    (get_config, test_goal, team/delay and WiFi changes).

    The listener is supervised: whatever goes wrong (the adapter resets,
    bluetoothd is restarted by a package upgrade, an unexpected error), it is
    torn down and rebuilt after a short pause for as long as the server is
    meant to be running.
    """

    CLIENT_IDLE_TIMEOUT = 60
    BIND_RETRY_SECONDS = 10
    RESTART_BACKOFF_SECONDS = 5
    # How often an idle listener checks the adapter is still up and visible
    ADAPTER_CHECK_SECONDS = 300

    def __init__(self, led_controller=None, config_store: Optional[ConfigStore] = None,
                 channel: int = 1, discoverable: bool = True,
                 on_config_changed: Optional[Callable[[], None]] = None,
                 device_name: Optional[str] = None,
                 game_clock=None):
        self.led_controller = led_controller
        self.device_name = device_name
        self.game_clock = game_clock
        self._handler: Optional[CommandHandler] = None
        self.config_store = config_store or ConfigStore()
        self.channel = channel
        # Discoverable so the app can find a stick it has not used before.
        # With False only an app that remembers the address can connect.
        self.discoverable = discoverable
        self._on_config_changed = on_config_changed
        self._lock = threading.Lock()
        # Each start() gets its own stop flag, so a thread from an earlier
        # start can never be revived by a later one.
        self._stop_event: Optional[threading.Event] = None
        self._server_socket: Optional[socket.socket] = None
        self._client_socket: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def _config_received(self, _received: ReceivedConfig) -> None:
        if self._on_config_changed:
            self._on_config_changed()

    def _prepare_adapter(self) -> None:
        _ensure_adapter_up()
        # Before the stick becomes visible: a pairing left over from the
        # phone's Bluetooth settings makes the controller reject that phone
        # before our socket ever sees it.
        clear_paired_devices()
        if self.device_name is None:
            self.device_name = stick_name()
        _set_device_name(self.device_name)
        if self._handler is not None:
            self._handler.device_name = self.device_name
        _set_scan_mode(discoverable=self.discoverable)
        _register_sdp_service(self.channel)

    def is_busy(self) -> bool:
        """True while a request from the app is being handled."""
        handler = self._handler
        return bool(handler and handler.busy)

    def _listen_and_serve(self, handler: CommandHandler, stop: threading.Event) -> None:
        """One life of the listening socket. Returns or raises when it is no longer usable."""
        self._prepare_adapter()

        server_socket = None
        try:
            # The channel may still be held briefly by a listener that just
            # stopped, or the adapter may not be ready yet: keep trying.
            while server_socket is None:
                if stop.is_set():
                    return
                try:
                    server_socket = _create_server_socket(self.channel, accept_timeout=5)
                except (OSError, RuntimeError) as e:
                    log.warning(f"Background BT server could not listen ({e}); retrying in {self.BIND_RETRY_SECONDS}s")
                    if stop.wait(self.BIND_RETRY_SECONDS):
                        return
            with self._lock:
                self._server_socket = server_socket
            log.info(f"Background Bluetooth command server listening on channel {self.channel}")

            last_adapter_check = time.monotonic()
            while not stop.is_set():
                try:
                    client_socket, client_info = server_socket.accept()
                except socket.timeout:
                    if time.monotonic() - last_adapter_check >= self.ADAPTER_CHECK_SECONDS:
                        last_adapter_check = time.monotonic()
                        if not _adapter_ready(self.discoverable):
                            log.warning("Bluetooth adapter lost its state - setting it up again")
                            self._prepare_adapter()
                    continue
                # Any other accept error propagates: the listener is rebuilt.

                log.info(f"Background BT server: client connected from {client_info}")
                with self._lock:
                    self._client_socket = client_socket
                try:
                    _serve_client(client_socket, handler, self.CLIENT_IDLE_TIMEOUT, lambda: not stop.is_set())
                finally:
                    with self._lock:
                        self._client_socket = None
                    try:
                        client_socket.close()
                    except OSError:
                        pass
                    log.info("Background BT server: client disconnected")
        finally:
            with self._lock:
                if self._server_socket is server_socket:
                    self._server_socket = None
            if server_socket is not None:
                try:
                    server_socket.close()
                except OSError:
                    pass

    def _run(self, stop: threading.Event) -> None:
        log.info("Background Bluetooth command server starting...")
        handler = CommandHandler(
            led_controller=self.led_controller,
            config_store=self.config_store,
            on_config_received=self._config_received,
            device_name=self.device_name,
            game_clock=self.game_clock,
        )
        self._handler = handler
        while not stop.is_set():
            try:
                self._listen_and_serve(handler, stop)
            except Exception as e:
                if not stop.is_set():
                    log.error(f"Background BT server error: {e}")
            if stop.wait(self.RESTART_BACKOFF_SECONDS):
                break
            log.info("Restarting background Bluetooth listener...")
        log.info("Background Bluetooth command server stopped")

    def start(self) -> bool:
        if self.is_running():
            return True
        stop = threading.Event()
        self._stop_event = stop
        self._thread = threading.Thread(target=self._run, args=(stop,), daemon=True,
                                        name="BluetoothCommandServer")
        self._thread.start()
        return True

    def stop(self) -> None:
        log.info("Stopping background Bluetooth command server...")
        if self._stop_event:
            self._stop_event.set()
        with self._lock:
            server_socket, client_socket = self._server_socket, self._client_socket
        # Hang up on a connected client too: its thread would otherwise sit
        # in recv() until the idle timeout and keep answering after stop().
        if client_socket is not None:
            try:
                client_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client_socket.close()
            except OSError:
                pass
        if server_socket is not None:
            try:
                server_socket.close()
            except OSError:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=7.0)

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive()
                    and self._stop_event and not self._stop_event.is_set())
