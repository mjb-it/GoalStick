import json
import socket
import sys
from unittest.mock import MagicMock

import pytest

# Mock nhlpy before any StickCheck imports
sys.modules['nhlpy'] = MagicMock()

import StickCheck.bluetooth_server as bluetooth_server
from StickCheck.bluetooth_server import (
    MessageFramer,
    FramingError,
    CommandHandler,
    BluetoothServer,
    BluetoothServerConfig,
    encode_response,
    TEST_GOAL_MIN_INTERVAL,
)
from StickCheck.config_store import ConfigStore


class TestMessageFramer:
    def test_single_newline_delimited(self):
        f = MessageFramer()
        assert f.feed(b'{"type":"ping"}\n') == [{"type": "ping"}]

    def test_legacy_bare_object(self):
        f = MessageFramer()
        assert f.feed(b'{"type":"ping"}') == [{"type": "ping"}]

    def test_fragmented_across_reads(self):
        f = MessageFramer()
        assert f.feed(b'{"type":"con') == []
        assert f.feed(b'fig","team_abbr":"TOR"}') == [{"type": "config", "team_abbr": "TOR"}]

    def test_two_messages_in_one_read(self):
        f = MessageFramer()
        msgs = f.feed(b'{"type":"get_config"}{"type":"test_goal"}\n')
        assert msgs == [{"type": "get_config"}, {"type": "test_goal"}]

    def test_two_newline_messages_in_one_read(self):
        f = MessageFramer()
        msgs = f.feed(b'{"type":"a"}\n{"type":"b"}\n')
        assert msgs == [{"type": "a"}, {"type": "b"}]

    def test_non_json_line_discarded(self):
        f = MessageFramer()
        assert f.feed(b'hello there\n{"type":"ping"}\n') == [{"type": "ping"}]

    def test_non_object_json_ignored(self):
        f = MessageFramer()
        assert f.feed(b'123\n"str"\n{"type":"ping"}\n') == [{"type": "ping"}]

    def test_oversize_message_raises(self):
        f = MessageFramer(max_message_bytes=64)
        with pytest.raises(FramingError):
            f.feed(b'{"type":"' + b'x' * 100)

    def test_garbage_without_newline_eventually_raises(self):
        f = MessageFramer(max_message_bytes=32)
        with pytest.raises(FramingError):
            for _ in range(10):
                f.feed(b'not json ' * 2)

    def test_split_multibyte_utf8(self):
        f = MessageFramer()
        payload = json.dumps({"type": "config", "wifi_ssid": "Café"}, ensure_ascii=False).encode("utf-8")
        split = payload.index("é".encode("utf-8")) + 1  # split inside the 2-byte char
        assert f.feed(payload[:split]) == []
        assert f.feed(payload[split:] + b"\n") == [{"type": "config", "wifi_ssid": "Café"}]

    def test_invalid_utf8_raises(self):
        f = MessageFramer()
        with pytest.raises(FramingError):
            f.feed(b'{"type":"\xff\xfe\xfd\xfc\xfb"}\n')

    def test_whitespace_only_ignored(self):
        f = MessageFramer()
        assert f.feed(b"\r\n  \n") == []

    def test_encode_response_newline_terminated(self):
        out = encode_response({"status": "ok"})
        assert out.endswith(b"\n")
        assert json.loads(out) == {"status": "ok"}


@pytest.fixture
def store(temp_config_file):
    return ConfigStore(config_path=temp_config_file)


@pytest.fixture
def led():
    led = MagicMock()
    led.known_teams.return_value = ["WSH", "TOR", "BOS"]
    led.celebrate.return_value = True
    return led


@pytest.fixture
def handler(store, led):
    h = CommandHandler(led_controller=led, config_store=store, allow_wifi=False)
    h._get_ip_address = lambda: "10.0.0.5"
    return h


class TestCommandHandler:
    def test_ping(self, handler):
        assert handler.handle({"type": "ping"}) == {"status": "ok", "type": "pong"}

    def test_unknown_type(self, handler):
        resp = handler.handle({"type": "reboot"})
        assert resp["status"] == "error"

    def test_missing_type(self, handler):
        assert handler.handle({})["status"] == "error"
        assert handler.handle({"type": 5})["status"] == "error"

    def test_get_config(self, handler, store):
        store.set_team("TOR")
        resp = handler.handle({"type": "get_config"})
        assert resp["status"] == "ok"
        assert resp["config"]["team_abbr"] == "TOR"
        assert resp["config"]["celebration_delay_seconds"] == 0
        assert resp["config"]["ip_address"] == "10.0.0.5"

    def test_test_goal_uses_configured_team(self, handler, store, led):
        store.set_team("BOS")
        assert handler.handle({"type": "test_goal"})["status"] == "ok"
        led.celebrate.assert_called_once_with("BOS")

    def test_test_goal_rate_limited(self, handler, led):
        assert handler.handle({"type": "test_goal"})["status"] == "ok"
        assert handler.handle({"type": "test_goal"})["status"] == "error"
        assert led.celebrate.call_count == 1
        handler._last_test_goal -= TEST_GOAL_MIN_INTERVAL + 1
        assert handler.handle({"type": "test_goal"})["status"] == "ok"

    def test_test_goal_without_led(self, store):
        h = CommandHandler(led_controller=None, config_store=store)
        assert h.handle({"type": "test_goal"})["status"] == "error"

    def test_config_updates_team_and_delay(self, handler, store):
        resp = handler.handle({"type": "config", "team_abbr": "tor", "celebration_delay_seconds": 30})
        assert resp["status"] == "ok"
        assert resp["wifi"] == "skipped"
        assert store.get_team() == "TOR"
        assert store.get_celebration_delay() == 30

    def test_config_rejects_unknown_team(self, handler, store):
        store.set_team("WSH")
        resp = handler.handle({"type": "config", "team_abbr": "ZZZ"})
        assert resp["status"] == "error"
        assert store.get_team() == "WSH"

    def test_config_rejects_malformed_team(self, handler, store):
        store.set_team("WSH")
        for bad in ("", "T", "TORONTO", "../x", 12, None):
            resp = handler.handle({"type": "config", "team_abbr": bad})
            if bad is None:
                assert resp["status"] == "ok"  # absent = unchanged
            else:
                assert resp["status"] == "error", bad
        assert store.get_team() == "WSH"

    def test_config_missing_team_keeps_current(self, handler, store):
        store.set_team("BOS")
        resp = handler.handle({"type": "config", "celebration_delay_seconds": 10})
        assert resp["status"] == "ok"
        assert store.get_team() == "BOS"
        assert store.get_celebration_delay() == 10

    def test_config_clamps_delay(self, handler, store):
        handler.handle({"type": "config", "celebration_delay_seconds": 9999})
        assert store.get_celebration_delay() == 180

    def test_config_rejects_bad_delay(self, handler):
        assert handler.handle({"type": "config", "celebration_delay_seconds": "lots"})["status"] == "error"
        assert handler.handle({"type": "config", "celebration_delay_seconds": True})["status"] == "error"
        assert handler.handle({"type": "config", "celebration_delay_seconds": [1]})["status"] == "error"

    def test_wifi_refused_outside_pairing_mode(self, handler, store, monkeypatch):
        import StickCheck.wifi_config as wc
        called = []
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: called.append((s, p)) or True)
        resp = handler.handle({"type": "config", "team_abbr": "TOR",
                               "wifi_ssid": "Home", "wifi_password": "secret123"})
        assert resp["status"] == "error"
        assert called == []
        assert store.get_team() == "WSH"  # nothing applied

    def test_ssid_without_password_is_ignored(self, handler, store, monkeypatch):
        import StickCheck.wifi_config as wc
        called = []
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: called.append(1) or True)
        resp = handler.handle({"type": "config", "team_abbr": "TOR", "wifi_ssid": "Home", "wifi_password": ""})
        assert resp == {"status": "ok", "wifi": "skipped"}
        assert store.get_team() == "TOR"
        assert called == []

    def test_password_without_ssid_rejected(self, store, led):
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True)
        assert h.handle({"type": "config", "wifi_password": "secret123"})["status"] == "error"

    def test_non_string_wifi_fields_rejected(self, store, led):
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True)
        assert h.handle({"type": "config", "wifi_ssid": 5, "wifi_password": "secret123"})["status"] == "error"

    def test_wifi_applied_in_pairing_mode(self, store, led, monkeypatch):
        import StickCheck.wifi_config as wc
        called = []
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: called.append((s, p)) or True)
        received = []
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True,
                           on_config_received=received.append)
        resp = h.handle({"type": "config", "team_abbr": "TOR",
                         "wifi_ssid": "Home", "wifi_password": "secret123"})
        assert resp == {"status": "ok", "wifi": "ok"}
        assert called == [("Home", "secret123")]
        assert store.get_team() == "TOR"
        assert len(received) == 1
        assert received[0].wifi_ssid == "Home"
        assert received[0].team_abbr == "TOR"
        assert h.last_received_config is received[0]

    def test_wifi_failure_reported(self, store, led, monkeypatch):
        import StickCheck.wifi_config as wc
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: False)
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True)
        resp = h.handle({"type": "config", "team_abbr": "TOR",
                         "wifi_ssid": "Home", "wifi_password": "secret123"})
        assert resp["status"] == "error"
        assert store.get_team() == "TOR"  # team still saved so the user can retry wifi only

    def test_wifi_invalid_credentials_rejected_before_configure(self, store, led, monkeypatch):
        import StickCheck.wifi_config as wc
        called = []
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: called.append(1) or True)
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True)
        resp = h.handle({"type": "config", "wifi_ssid": "Home\n", "wifi_password": "secret123"})
        assert resp["status"] == "error"
        resp = h.handle({"type": "config", "wifi_ssid": "Home", "wifi_password": "short"})
        assert resp["status"] == "error"
        assert called == []

    def test_handler_exception_becomes_error_response(self, handler, led):
        led.celebrate.side_effect = RuntimeError("serial exploded")
        resp = handler.handle({"type": "test_goal"})
        assert resp["status"] == "error"


# ---------------------------------------------------------------------------
# Pairing-mode server
# ---------------------------------------------------------------------------

class FakeClientSocket:
    """A client that sends the given chunks, then hangs up."""

    def __init__(self, chunks=()):
        self.chunks = list(chunks)
        self.sent = b""

    def settimeout(self, _timeout):
        pass

    def recv(self, _n):
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data):
        self.sent += data

    def close(self):
        pass


class FakeServerSocket:
    """Hands out one client, then behaves like an idle listening socket."""

    def __init__(self, client=None):
        self.client = client

    def accept(self):
        if self.client is None:
            raise socket.timeout()
        client, self.client = self.client, None
        return client, ("AA:BB:CC:DD:EE:FF", 1)

    def close(self):
        pass


def led_commands(led):
    return [c.args[0] for c in led._send_command.call_args_list]


@pytest.fixture
def pairing_env(monkeypatch, store, led):
    """Stub out the adapter, SDP and sockets so BluetoothServer.start() can run."""
    led.is_connected.return_value = True
    monkeypatch.setattr(BluetoothServer, "_setup_bluetooth", lambda self: True)
    monkeypatch.setattr(BluetoothServer, "FLASH_SECONDS", 0)
    monkeypatch.setattr(bluetooth_server, "_register_sdp_service", lambda channel: None)
    monkeypatch.setattr(bluetooth_server, "_set_scan_mode", lambda discoverable: None)
    monkeypatch.setattr(bluetooth_server, "clear_paired_devices", lambda: True, raising=False)
    monkeypatch.setattr(bluetooth_server, "ConfigStore", lambda: store)

    def make(client=None, timeout=5):
        fake = FakeServerSocket(client)
        monkeypatch.setattr(bluetooth_server, "_create_server_socket",
                            lambda channel, accept_timeout: fake)
        return BluetoothServer(BluetoothServerConfig(device_name="test", timeout=timeout),
                               led_controller=led)

    return make


class TestPairingServer:

    def test_connection_alone_completes_pairing(self, pairing_env, led):
        server = pairing_env(client=FakeClientSocket())

        assert server.start() is True

        assert server.paired is True
        assert server.last_received_config is None
        cmds = led_commands(led)
        assert cmds[0] == "C:0000FF", "blue while waiting"
        assert "C:00FF00" in cmds, "green once the app connects"
        assert cmds.index("C:00FF00") > cmds.index("C:0000FF")
        assert "C:00FFFF" not in cmds, "no separate 'connected' colour"
        led.idle.assert_called()  # strip ends dark
        assert server._blink_thread is None

    def test_config_sent_during_pairing_is_kept(self, pairing_env, led, store):
        client = FakeClientSocket([encode_response({"type": "config", "team_abbr": "TOR"})])
        server = pairing_env(client=client)

        assert server.start() is True

        assert server.last_received_config.team_abbr == "TOR"
        assert store.get_team() == "TOR"
        assert json.loads(client.sent.decode().strip())["status"] == "ok"

    def test_timeout_without_connection_flashes_red(self, pairing_env, led):
        server = pairing_env(client=None, timeout=0.05)

        assert server.start() is False

        assert server.paired is False
        cmds = led_commands(led)
        assert cmds[0] == "C:0000FF"
        assert "C:FF0000" in cmds
        assert "C:00FF00" not in cmds
        led.idle.assert_called()
        assert server._blink_thread is None

    def test_bonds_are_cleared_before_listening(self, pairing_env, monkeypatch):
        """A stale bond makes the controller reject the phone before our socket
        ever sees it, so pairing mode must start from an empty bond list."""
        events = []
        monkeypatch.setattr(bluetooth_server, "clear_paired_devices",
                            lambda: events.append("clear") or True)
        server = pairing_env(client=FakeClientSocket())
        real_create = bluetooth_server._create_server_socket
        monkeypatch.setattr(bluetooth_server, "_create_server_socket",
                            lambda channel, accept_timeout: events.append("listen")
                            or real_create(channel, accept_timeout))

        assert server.start() is True

        assert events == ["clear", "listen"]

    def test_pairing_proceeds_when_clearing_bonds_fails(self, pairing_env, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "clear_paired_devices", lambda: False)
        server = pairing_env(client=FakeClientSocket())

        assert server.start() is True
        assert server.paired is True


# ---------------------------------------------------------------------------
# _ensure_adapter_up
# ---------------------------------------------------------------------------

class TestEnsureAdapterUp:

    def test_disables_le_once_adapter_is_up(self, monkeypatch):
        """With LE enabled, the kernel follows the app's non-bonding Just Works
        pairing with a BR/EDR SMP pairing request (cross-transport key
        derivation). Android treats that as a bonding attempt on a link it
        asked to keep bond-free and drops the ACL before RFCOMM comes up.
        GoalStick is classic-only, so LE is switched off at every start."""
        commands = []
        stdin_for = {}

        def fake_run(cmd, timeout=10, input=None):
            commands.append(cmd)
            stdin_for[tuple(cmd)] = input
            if cmd == ["hciconfig", "hci0"]:
                return True, "hci0:\tType: Primary  Bus: UART\n\tUP RUNNING PSCAN\n"
            return True, ""

        monkeypatch.setattr(bluetooth_server, "_run_command", fake_run)
        monkeypatch.setattr(bluetooth_server.time, "sleep", lambda _s: None)

        assert bluetooth_server._ensure_adapter_up() is True

        le_off = ["sudo", "btmgmt", "le", "off"]
        assert le_off in commands
        # Only after the adapter is confirmed up, so the power-on sequence
        # cannot switch LE back on behind us.
        assert commands.index(le_off) > commands.index(["hciconfig", "hci0"])
        # btmgmt never returns when stdin is at EOF (as it is under systemd);
        # it needs a line on stdin. Observed on BlueZ 5.82.
        assert stdin_for[tuple(le_off)] == "\n"


# ---------------------------------------------------------------------------
# clear_paired_devices
# ---------------------------------------------------------------------------

@pytest.fixture
def bluetoothctl(monkeypatch):
    """Fake _run_command: returns the given `paired-devices` output and records
    every command issued."""
    state = {"listing": (True, ""), "commands": []}

    def fake_run(cmd, timeout=10):
        state["commands"].append(cmd)
        # BlueZ >= 5.65 dropped `paired-devices`; `devices Paired` is the
        # replacement and what the Pi's 5.82 understands.
        if cmd == ["bluetoothctl", "devices", "Paired"]:
            return state["listing"]
        if cmd[:2] == ["bluetoothctl", "paired-devices"]:
            return False, "Invalid command in menu main: paired-devices"
        return True, ""

    monkeypatch.setattr(bluetooth_server, "_run_command", fake_run)
    return state


def removed(state):
    return [c[2] for c in state["commands"] if c[:2] == ["bluetoothctl", "remove"]]


class TestClearPairedDevices:

    def test_removes_every_bonded_device(self, bluetoothctl):
        bluetoothctl["listing"] = (True, "Device 64:9D:38:D5:6E:71 Pixel 10 Pro Fold\n"
                                         "Device AA:BB:CC:DD:EE:FF Other phone\n")

        assert bluetooth_server.clear_paired_devices() is True

        assert removed(bluetoothctl) == ["64:9D:38:D5:6E:71", "AA:BB:CC:DD:EE:FF"]

    def test_nothing_bonded_is_a_no_op(self, bluetoothctl):
        bluetoothctl["listing"] = (True, "")

        assert bluetooth_server.clear_paired_devices() is True

        assert removed(bluetoothctl) == []

    def test_only_well_formed_addresses_are_removed(self, bluetoothctl):
        bluetoothctl["listing"] = (True, "Device 64:9D:38:D5:6E:71 Pixel\n"
                                         "Device notanaddress Bogus\n"
                                         "Agent registered\n"
                                         "Device\n")

        bluetooth_server.clear_paired_devices()

        assert removed(bluetoothctl) == ["64:9D:38:D5:6E:71"]

    def test_listing_failure_returns_false_without_removing(self, bluetoothctl):
        bluetoothctl["listing"] = (False, "Failed to connect to bluetoothd")

        assert bluetooth_server.clear_paired_devices() is False

        assert removed(bluetoothctl) == []


# ---------------------------------------------------------------------------
# Robustness: hostile input and listener recovery
# ---------------------------------------------------------------------------

class TestFramerHostileInput:
    @pytest.mark.parametrize("payload", [b"[" * 3000, b"[" * 1500 + b"\n", b'{"a":' * 3000],
                             ids=["arrays", "arrays-newline", "objects"])
    def test_deep_nesting_is_a_framing_error(self, payload):
        # The JSON decoder raises RecursionError here; it must not escape as
        # anything other than "drop this client".
        f = MessageFramer(max_message_bytes=1 << 20)
        with pytest.raises(FramingError):
            f.feed(payload)


class TestServeClient:
    def test_unexpected_error_drops_the_client_not_the_server(self, handler, monkeypatch):
        def explode(self, chunk):
            raise RuntimeError("bug in framing")
        monkeypatch.setattr(MessageFramer, "feed", explode)
        client = FakeClientSocket([b'{"type":"ping"}\n'])
        bluetooth_server._serve_client(client, handler, 5, lambda: True)  # must not raise

    def test_deeply_nested_message_gets_an_error_reply(self, handler):
        client = FakeClientSocket([b"[" * 1024, b"[" * 1024])
        bluetooth_server._serve_client(client, handler, 5, lambda: True)
        assert json.loads(client.sent)["status"] == "error"


class TestCommandHandlerRobustness:
    def test_first_test_goal_allowed_right_after_boot(self, handler, led, monkeypatch):
        # time.monotonic() counts from boot; the rate limit must not refuse
        # the first request just because the clock reads under 3 seconds.
        monkeypatch.setattr(bluetooth_server.time, "monotonic", lambda: 0.5)
        assert handler.handle({"type": "test_goal"})["status"] == "ok"

    def test_rejected_wifi_leaves_team_and_delay_untouched(self, store, led):
        store.set_team("WSH")
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True)
        resp = h.handle({"type": "config", "team_abbr": "TOR", "celebration_delay_seconds": 9,
                         "wifi_ssid": "Home", "wifi_password": "short"})
        assert resp["status"] == "error"
        assert store.get_team() == "WSH"
        assert store.get_celebration_delay() == 0

    def test_wifi_refused_outside_pairing_leaves_team_untouched(self, handler, store):
        store.set_team("WSH")
        resp = handler.handle({"type": "config", "team_abbr": "TOR",
                               "wifi_ssid": "Home", "wifi_password": "longenough"})
        assert resp["status"] == "error"
        assert store.get_team() == "WSH"


class BlockingClientSocket:
    """A connected client that says nothing until the server hangs up on it."""

    def __init__(self):
        import threading
        self.closed = threading.Event()
        self.reading = threading.Event()
        self.sent = b""

    def settimeout(self, _timeout):
        pass

    def recv(self, _n):
        self.reading.set()
        if not self.closed.wait(10):
            raise socket.timeout()
        raise OSError("socket closed")

    def sendall(self, data):
        self.sent += data

    def shutdown(self, _how):
        self.closed.set()

    def close(self):
        self.closed.set()


class ScriptedServerSocket:
    """Listening socket that hands out the given clients (or raises the given errors) in order."""

    def __init__(self, script=()):
        self.script = list(script)
        self.closed = False

    def accept(self):
        if self.closed:
            raise OSError("closed")
        if not self.script:
            import time as _time
            _time.sleep(0.01)
            raise socket.timeout()
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, ("AA:BB:CC:DD:EE:FF", 1)

    def close(self):
        self.closed = True


def wait_for(predicate, timeout=3.0):
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if predicate():
            return True
        _time.sleep(0.01)
    return False


@pytest.fixture
def background_env(monkeypatch, store, led):
    """Stub the adapter and sockets so BluetoothCommandServer can run on any machine."""
    from StickCheck.bluetooth_server import BluetoothCommandServer
    monkeypatch.setattr(bluetooth_server, "_ensure_adapter_up", lambda attempts=3: True)
    monkeypatch.setattr(bluetooth_server, "_set_scan_mode", lambda discoverable: None)
    monkeypatch.setattr(bluetooth_server, "_register_sdp_service", lambda channel: None)
    monkeypatch.setattr(bluetooth_server, "clear_paired_devices", lambda: True)
    monkeypatch.setattr(bluetooth_server, "_set_device_name", lambda name: None)
    monkeypatch.setattr(bluetooth_server, "stick_name", lambda: "GoalStick-0720")
    monkeypatch.setattr(BluetoothCommandServer, "RESTART_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(BluetoothCommandServer, "BIND_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(CommandHandler, "_get_ip_address", staticmethod(lambda: "10.0.0.5"))
    servers = []

    def make(*listeners, **kwargs):
        queue = list(listeners)
        made = []

        def create(channel, accept_timeout):
            if not queue:
                raise OSError("no adapter")
            sock = queue.pop(0)
            if isinstance(sock, Exception):
                raise sock
            made.append(sock)
            return sock

        monkeypatch.setattr(bluetooth_server, "_create_server_socket", create)
        server = BluetoothCommandServer(led_controller=led, config_store=store, **kwargs)
        server.made = made
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.stop()


class TestBackgroundServer:
    def test_serves_a_client(self, background_env):
        client = FakeClientSocket([b'{"type":"ping"}\n'])
        server = background_env(ScriptedServerSocket([client]))
        server.start()
        assert wait_for(lambda: b"pong" in client.sent)

    def test_listener_is_rebuilt_after_an_accept_error(self, background_env):
        # e.g. bluetoothd restarted underneath us (a bluez upgrade does this).
        client = FakeClientSocket([b'{"type":"ping"}\n'])
        server = background_env(ScriptedServerSocket([OSError("adapter went away")]),
                                ScriptedServerSocket([client]))
        server.start()
        assert wait_for(lambda: b"pong" in client.sent)
        assert server.is_running()

    def test_keeps_serving_after_a_hostile_client(self, background_env):
        hostile = FakeClientSocket([b"[" * 1024, b"[" * 1024])
        friendly = FakeClientSocket([b'{"type":"ping"}\n'])
        server = background_env(ScriptedServerSocket([hostile, friendly]))
        server.start()
        assert wait_for(lambda: b"pong" in friendly.sent)

    def test_keeps_trying_when_the_adapter_is_not_ready(self, background_env):
        client = FakeClientSocket([b'{"type":"ping"}\n'])
        server = background_env(RuntimeError("no adapter address"), ScriptedServerSocket([client]))
        server.start()
        assert wait_for(lambda: b"pong" in client.sent)

    def test_stop_hangs_up_on_a_connected_client(self, background_env):
        # Pairing mode needs the channel now, not after the idle timeout.
        import time as _time
        client = BlockingClientSocket()
        server = background_env(ScriptedServerSocket([client]))
        server.start()
        assert client.reading.wait(3)
        started = _time.monotonic()
        server.stop()
        assert _time.monotonic() - started < 2
        assert client.closed.is_set()
        assert not server.is_running()

    def test_can_be_started_again_after_stop(self, background_env):
        first = FakeClientSocket([b'{"type":"ping"}\n'])
        second = FakeClientSocket([b'{"type":"ping"}\n'])
        server = background_env(ScriptedServerSocket([first]), ScriptedServerSocket([second]))
        server.start()
        assert wait_for(lambda: b"pong" in first.sent)
        server.stop()
        server.start()
        assert wait_for(lambda: b"pong" in second.sent)
        assert server.is_running()

    def test_saved_config_is_announced(self, background_env, store):
        changed = []
        client = FakeClientSocket([b'{"type":"config","team_abbr":"TOR"}\n'])
        server = background_env(ScriptedServerSocket([client]), on_config_changed=lambda: changed.append(1))
        server.start()
        assert wait_for(lambda: changed == [1])
        assert store.get_team() == "TOR"


class TestAdapterUpkeep:
    def test_sdp_record_is_not_added_twice(self, monkeypatch):
        cmds = []

        def run(cmd, timeout=10, input=None):
            cmds.append(cmd)
            if "browse" in cmd:
                return True, 'Service Name: Serial Port\n  "RFCOMM" (0x0003)\n    Channel: 1\n'
            return True, ""

        monkeypatch.setattr(bluetooth_server, "_run_command", run)
        bluetooth_server._register_sdp_service(1)
        assert not any("add" in c for c in cmds)

    def test_sdp_record_added_when_missing(self, monkeypatch):
        cmds = []

        def run(cmd, timeout=10, input=None):
            cmds.append(cmd)
            return True, ""

        monkeypatch.setattr(bluetooth_server, "_run_command", run)
        bluetooth_server._register_sdp_service(1)
        assert any("add" in c for c in cmds)

    @pytest.mark.parametrize("status,healthy", [
        ("hci0: UP RUNNING PSCAN ISCAN", True),
        ("hci0: UP RUNNING PSCAN", False),     # discoverable was lost
        ("hci0: UP RUNNING", False),           # not even connectable
        ("hci0: DOWN", False),
    ])
    def test_adapter_state_check(self, monkeypatch, status, healthy):
        monkeypatch.setattr(bluetooth_server, "_run_command", lambda cmd, timeout=10, input=None: (True, status))
        assert bluetooth_server._adapter_ready(discoverable=True) is healthy

    def test_connectable_only_does_not_need_iscan(self, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "_run_command",
                            lambda cmd, timeout=10, input=None: (True, "hci0: UP RUNNING PSCAN"))
        assert bluetooth_server._adapter_ready(discoverable=False) is True


class TestDiscoverability:
    """BlueZ turns discoverable mode off again after DiscoverableTimeout: 180 s unless told otherwise."""

    def commands(self, monkeypatch, discoverable):
        cmds = []
        monkeypatch.setattr(bluetooth_server, "_run_command",
                            lambda cmd, timeout=10, input=None: cmds.append(cmd) or (True, ""))
        bluetooth_server._set_scan_mode(discoverable=discoverable)
        return cmds

    def test_stick_stays_discoverable_for_as_long_as_the_server_runs(self, monkeypatch):
        # Otherwise a phone that has never connected (or was told to forget
        # the stick) can only find it during the first 3 minutes after start.
        cmds = self.commands(monkeypatch, True)
        timeout = ["bluetoothctl", "discoverable-timeout", "0"]
        assert timeout in cmds
        assert cmds.index(timeout) < cmds.index(["bluetoothctl", "discoverable", "on"])

    def test_turning_discoverable_off_does_not_touch_the_timeout(self, monkeypatch):
        cmds = self.commands(monkeypatch, False)
        assert not any("discoverable-timeout" in c for c in cmds)
        assert ["bluetoothctl", "discoverable", "off"] in cmds


class TestStickName:
    """Every stick names itself, so the app can recognise one it has never seen."""

    def test_name_ends_with_the_last_four_characters_of_the_address(self, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "_get_local_bluetooth_address", lambda: "b8:27:eb:67:07:20")
        assert bluetooth_server.stick_name() == "GoalStick-0720"

    def test_two_sticks_from_one_image_get_different_names(self, monkeypatch):
        names = []
        for address in ("B8:27:EB:67:07:20", "B8:27:EB:11:3A:9C"):
            monkeypatch.setattr(bluetooth_server, "_get_local_bluetooth_address", lambda a=address: a)
            names.append(bluetooth_server.stick_name())
        assert names == ["GoalStick-0720", "GoalStick-3A9C"]

    def test_still_recognisable_when_the_address_cannot_be_read(self, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "_get_local_bluetooth_address", lambda: None)
        assert bluetooth_server.stick_name() == "GoalStick"

    def test_pairing_mode_uses_the_same_name(self, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "stick_name", lambda: "GoalStick-0720")
        assert BluetoothServer().config.device_name == "GoalStick-0720"

    def test_a_configured_name_wins(self, monkeypatch):
        monkeypatch.setattr(bluetooth_server, "stick_name", lambda: "GoalStick-0720")
        assert BluetoothServer(BluetoothServerConfig(device_name="bench")).config.device_name == "bench"


class TestPairingIsRefused:
    """
    The app never pairs. A pairing made from the phone's Bluetooth settings
    leaves a key on both sides; once one side loses it the phone is locked
    out ("incorrect PIN or passkey"). So the adapter never accepts one.
    """

    @pytest.mark.parametrize("discoverable", [True, False])
    def test_adapter_is_never_pairable(self, monkeypatch, discoverable):
        cmds = []
        monkeypatch.setattr(bluetooth_server, "_run_command",
                            lambda cmd, timeout=10, input=None: cmds.append(cmd) or (True, ""))
        bluetooth_server._set_scan_mode(discoverable=discoverable)
        assert ["bluetoothctl", "pairable", "off"] in cmds
        assert ["bluetoothctl", "pairable", "on"] not in cmds

    def test_everyday_listener_clears_old_pairings_and_names_the_stick_before_it_is_visible(
            self, background_env, monkeypatch):
        calls = []
        monkeypatch.setattr(bluetooth_server, "clear_paired_devices", lambda: calls.append("clear") or True)
        monkeypatch.setattr(bluetooth_server, "_set_device_name", lambda name: calls.append(name))
        monkeypatch.setattr(bluetooth_server, "_set_scan_mode", lambda discoverable: calls.append("visible"))
        server = background_env(ScriptedServerSocket([]))
        server.start()
        assert wait_for(lambda: "visible" in calls)
        assert calls[:3] == ["clear", "GoalStick-0720", "visible"]


class TestWifiState:
    """What the stick tells the app about WiFi, and when it accepts a change."""

    @pytest.fixture
    def wifi(self, monkeypatch):
        import StickCheck.wifi_config as wc
        state = {"configured": True, "ssid": "Home", "applied": []}
        monkeypatch.setattr(wc, "wifi_status", lambda: wc.WifiStatus(state["configured"], state["ssid"]))
        monkeypatch.setattr(wc, "is_wifi_configured", lambda: state["configured"])
        monkeypatch.setattr(wc, "configure_wifi", lambda s, p: state["applied"].append((s, p)) or True)
        monkeypatch.setattr(CommandHandler, "_get_ip_address", staticmethod(lambda: "10.0.0.5"))
        return state

    def config(self, handler):
        return handler.handle({"type": "get_config"})["config"]

    def test_app_is_told_the_network_and_that_a_change_needs_the_button(self, wifi, store, led):
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=False, device_name="GoalStick-0720")
        config = self.config(h)
        assert config["wifi_configured"] is True
        assert config["wifi_ssid"] == "Home"
        assert config["wifi_change_allowed"] is False
        assert config["name"] == "GoalStick-0720"

    def test_app_is_told_when_the_stick_has_no_wifi(self, wifi, store, led):
        wifi.update(configured=False, ssid=None)
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=False, device_name="x")
        config = self.config(h)
        assert config["wifi_configured"] is False
        assert config["wifi_ssid"] is None

    def test_pairing_mode_reports_that_wifi_can_be_changed(self, wifi, store, led):
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=True, device_name="x")
        assert self.config(h)["wifi_change_allowed"] is True

    def test_permission_can_change_while_a_client_is_connected(self, wifi, store, led):
        allowed = [False]
        h = CommandHandler(led_controller=led, config_store=store, allow_wifi=lambda: allowed[0], device_name="x")
        request = {"type": "config", "wifi_ssid": "Home", "wifi_password": "secret123"}
        assert h.handle(request)["status"] == "error"
        allowed[0] = True
        assert self.config(h)["wifi_change_allowed"] is True
        assert h.handle(request) == {"status": "ok", "wifi": "ok"}

    def test_a_stick_with_no_wifi_accepts_its_first_network_without_the_button(self, wifi, background_env):
        wifi.update(configured=False, ssid=None)
        client = FakeClientSocket([b'{"type":"config","wifi_ssid":"Home","wifi_password":"secret123"}\n'])
        server = background_env(ScriptedServerSocket([client]))
        server.start()
        assert wait_for(lambda: client.sent.endswith(b"\n"))
        assert json.loads(client.sent) == {"status": "ok", "wifi": "ok"}
        assert wifi["applied"] == [("Home", "secret123")]

    def test_a_stick_that_has_wifi_still_needs_the_button_to_change_it(self, wifi, background_env):
        client = FakeClientSocket([b'{"type":"config","wifi_ssid":"Other","wifi_password":"secret123"}\n'])
        server = background_env(ScriptedServerSocket([client]))
        server.start()
        assert wait_for(lambda: client.sent.endswith(b"\n"))
        assert json.loads(client.sent)["status"] == "error"
        assert wifi["applied"] == []

    def test_server_is_busy_while_a_request_is_being_handled(self, wifi, background_env, monkeypatch):
        import threading
        import StickCheck.wifi_config as wc
        wifi.update(configured=False, ssid=None)
        joining, finish = threading.Event(), threading.Event()

        def slow_join(ssid, password):
            joining.set()
            finish.wait(5)
            return True

        monkeypatch.setattr(wc, "configure_wifi", slow_join)
        client = FakeClientSocket([b'{"type":"config","wifi_ssid":"Home","wifi_password":"secret123"}\n'])
        server = background_env(ScriptedServerSocket([client]))
        assert server.is_busy() is False
        server.start()
        assert joining.wait(2)
        assert server.is_busy() is True
        finish.set()
        assert wait_for(lambda: not server.is_busy())
