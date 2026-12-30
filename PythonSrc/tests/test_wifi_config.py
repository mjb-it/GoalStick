import sys
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

from StickCheck import wifi_config as wc
from StickCheck.wifi_config import (
    validate_ssid,
    validate_passphrase,
    WifiValidationError,
    build_nm_keyfile,
    build_wpa_conf,
    _split_wpa_conf,
    _keyfile_ssid,
)


class TestValidation:
    def test_valid_ssid(self):
        assert validate_ssid("My Network") == "My Network"
        assert validate_ssid("Café-5G") == "Café-5G"
        assert validate_ssid("a" * 32) == "a" * 32

    @pytest.mark.parametrize("bad", ["", "a" * 33, "has\nnewline", "tab\there", "\x00", "é" * 17, None, 5])
    def test_invalid_ssid(self, bad):
        with pytest.raises(WifiValidationError):
            validate_ssid(bad)

    def test_valid_passphrase(self):
        assert validate_passphrase("password") == "password"
        assert validate_passphrase("p@ss w0rd! \"quoted\" 'single' \\back") == "p@ss w0rd! \"quoted\" 'single' \\back"
        assert validate_passphrase("x" * 63) == "x" * 63
        assert validate_passphrase("ab" * 32) == "ab" * 32  # 64 hex

    @pytest.mark.parametrize("bad", ["short", "x" * 64, "x" * 65, "pass\nword", "pässword", "", None, 123])
    def test_invalid_passphrase(self, bad):
        with pytest.raises(WifiValidationError):
            validate_passphrase(bad)

    def test_configure_wifi_rejects_invalid_without_touching_system(self, monkeypatch):
        touched = []
        monkeypatch.setattr(wc, "_nmcli_available", lambda: touched.append("nmcli") or True)
        monkeypatch.setattr(wc, "_configure_with_nmcli", lambda s, p: touched.append("configured") or True)
        assert wc.configure_wifi("ok", "short") is False
        assert wc.configure_wifi("bad\nssid", "goodpassword") is False
        assert touched == []

    def test_configure_wifi_uses_nmcli_when_present(self, monkeypatch):
        calls = []
        monkeypatch.setattr(wc, "_nmcli_available", lambda: True)
        monkeypatch.setattr(wc, "_configure_with_nmcli", lambda s, p: calls.append(("nm", s, p)) or True)
        monkeypatch.setattr(wc, "_configure_with_wpa_supplicant", lambda s, p: calls.append(("wpa", s, p)) or True)
        assert wc.configure_wifi("Home", "goodpassword") is True
        assert calls == [("nm", "Home", "goodpassword")]

    def test_configure_wifi_falls_back_to_wpa_supplicant_only_without_nmcli(self, monkeypatch):
        calls = []
        monkeypatch.setattr(wc, "_nmcli_available", lambda: False)
        monkeypatch.setattr(wc, "_configure_with_nmcli", lambda s, p: calls.append("nm") or False)
        monkeypatch.setattr(wc, "_configure_with_wpa_supplicant", lambda s, p: calls.append("wpa") or True)
        assert wc.configure_wifi("Home", "goodpassword") is True
        assert calls == ["wpa"]


class TestNetworkManagerKeyfile:
    def test_ssid_encoded_as_bytes(self):
        assert _keyfile_ssid("AB") == "65;66;"
        assert _keyfile_ssid("é") == "195;169;"

    def test_keyfile_contents(self):
        kf = build_nm_keyfile("Home;Net", "p=a;ss\\word", conn_uuid="1234")
        assert "[connection]" in kf
        assert "uuid=1234" in kf
        assert "type=wifi" in kf
        assert "ssid=" + _keyfile_ssid("Home;Net") in kf
        assert "key-mgmt=wpa-psk" in kf
        assert "psk=p=a;ss\\\\word" in kf  # backslash escaped
        assert "autoconnect=true" in kf

    def test_keyfile_leading_space_escaped(self):
        kf = build_nm_keyfile("Net", " leadingspace")
        assert "psk=\\s" + "leadingspace" in kf

    def test_nmcli_backend_writes_0600_and_activates(self, nm):
        assert wc._configure_with_nmcli("Home", "goodpassword") is True
        (path, content, mode), = nm.written
        assert mode == 0o600
        assert path.parent == nm.dir and path.name.startswith("goalstick-wifi")
        assert "psk=goodpassword" in content
        # The password never appears on any command line
        for cmd in nm.commands:
            assert "goodpassword" not in " ".join(cmd)
        assert any("reload" in cmd for cmd in nm.commands)
        assert any("up" in cmd for cmd in nm.commands)

    def test_nmcli_backend_removes_profile_on_activation_failure(self, nm):
        nm.fail_activation = True
        assert wc._configure_with_nmcli("Home", "wrongpassword") is False
        assert list(nm.dir.glob("goalstick-wifi*")) == []

    def test_working_profile_survives_a_failed_change(self, nm):
        # A typo while switching networks must not cost the network we have.
        old = nm.dir / "goalstick-wifi.nmconnection"
        old.write_text("[connection]\nid=Home\n")
        nm.fail_activation = True
        assert wc._configure_with_nmcli("NewNet", "typo-password") is False
        assert old.read_text() == "[connection]\nid=Home\n"
        assert list(nm.dir.glob("goalstick-wifi*")) == [old]

    def test_failed_change_reconnects_to_the_previous_network(self, nm):
        (nm.dir / "goalstick-wifi.nmconnection").write_text("[connection]\nid=Home\n")
        nm.fail_activation = True
        wc._configure_with_nmcli("NewNet", "typo-password")
        assert ["sudo", "nmcli", "device", "connect", wc.WIFI_INTERFACE] in nm.commands

    def test_old_profile_is_replaced_once_the_new_one_works(self, nm):
        old = nm.dir / "goalstick-wifi.nmconnection"
        old.write_text("[connection]\nid=Home\n")
        assert wc._configure_with_nmcli("NewNet", "goodpassword") is True
        remaining = list(nm.dir.glob("goalstick-wifi*"))
        assert len(remaining) == 1 and remaining[0] != old
        assert "psk=goodpassword" in remaining[0].read_text()

    def test_other_peoples_profiles_are_left_alone(self, nm):
        other = nm.dir / "preconfigured.nmconnection"
        other.write_text("x")
        assert wc._configure_with_nmcli("NewNet", "goodpassword") is True
        assert other.exists()

    def test_activation_timeout_cleans_up(self, nm):
        nm.timeout_activation = True
        assert wc._configure_with_nmcli("Home", "goodpassword") is False
        assert list(nm.dir.glob("goalstick-wifi*")) == []


@pytest.fixture
def nm(monkeypatch, temp_dir):
    """A fake NetworkManager: profile files in a temp dir, nmcli recorded."""

    class Env:
        dir = temp_dir
        commands = []
        written = []
        fail_activation = False
        timeout_activation = False

    env = Env()
    env.commands = []
    env.written = []

    class Result:
        def __init__(self, rc):
            self.returncode = rc
            self.stderr = "Secrets were required" if rc else ""
            self.stdout = ""

    def fake_write(path, content, mode=0o600):
        env.written.append((path, content, mode))
        path.write_text(content)
        return True

    def fake_run(cmd, **kwargs):
        env.commands.append(cmd)
        if "up" in cmd:
            if env.timeout_activation:
                raise wc.subprocess.TimeoutExpired(cmd, 60)
            return Result(1 if env.fail_activation else 0)
        return Result(0)

    monkeypatch.setattr(wc, "NM_CONNECTIONS_DIR", temp_dir)
    monkeypatch.setattr(wc, "NM_PROFILE_PATH", temp_dir / "goalstick-wifi.nmconnection")
    monkeypatch.setattr(wc, "write_system_file", fake_write)
    monkeypatch.setattr(wc.subprocess, "run", fake_run)
    return env


class TestWpaSupplicantConf:
    EXISTING = """ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
country=US

network={
\tssid="Old"
\tpsk=aaaa
}

network={
\tssid="Keep"
\tpsk=bbbb
}
"""

    def test_split(self):
        header, blocks = _split_wpa_conf(self.EXISTING)
        assert "update_config=1" in header
        assert len(blocks) == 2
        assert any('ssid="Old"' in "\n".join(b) for b in blocks)

    def test_replaces_existing_block_for_same_ssid(self):
        out = build_wpa_conf(self.EXISTING, "Old", "c" * 64)
        assert out.count("network={") == 2
        assert 'ssid="Old"' not in out
        assert "ssid=" + "Old".encode().hex() in out
        assert 'ssid="Keep"' in out
        assert "psk=" + "c" * 64 in out
        assert "#psk" not in out

    def test_replaces_existing_hex_block(self):
        existing = "update_config=1\n\nnetwork={\n\tssid=" + "Old".encode().hex() + "\n\tpsk=aaaa\n}\n"
        out = build_wpa_conf(existing, "Old", "c" * 64)
        assert out.count("network={") == 1
        assert "psk=aaaa" not in out

    def test_hostile_ssid_cannot_break_file(self):
        ssid = 'x"\n}\nnetwork={\n\tssid="evil'
        # Not valid per validate_ssid (newlines), but the builder must still be safe
        out = build_wpa_conf(self.EXISTING, ssid, "c" * 64)
        header, blocks = _split_wpa_conf(out)
        assert len(blocks) == 3
        assert "evil" not in out  # only the hex form appears

    def test_fresh_file_has_header(self):
        out = build_wpa_conf(None, "Home", "d" * 64)
        assert out.startswith("ctrl_interface=")
        assert out.count("network={") == 1

    def test_derive_psk_hex_passthrough(self):
        assert wc._derive_psk("Home", "AB" * 32) == "ab" * 32

    def test_derive_psk_uses_stdin(self, monkeypatch):
        seen = {}

        class Result:
            returncode = 0
            stderr = ""
            stdout = 'network={\n\tssid="Home"\n\t#psk="goodpassword"\n\tpsk=' + "e" * 64 + "\n}\n"

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["input"] = kwargs.get("input")
            return Result()

        monkeypatch.setattr(wc.subprocess, "run", fake_run)
        assert wc._derive_psk("Home", "goodpassword") == "e" * 64
        assert "goodpassword" not in seen["cmd"]
        assert seen["input"].strip() == "goodpassword"


class TestWifiStatus:
    """The network the stick is set up for, as shown in the app."""

    def nmcli(self, monkeypatch, connections, ssids):
        def run(cmd, **kwargs):
            out = MagicMock(returncode=0, stdout="", stderr="")
            if cmd[-2:] == ["connection", "show"]:
                out.stdout = connections
            elif "802-11-wireless.ssid" in cmd:
                out.stdout = ssids[cmd[-1]] + "\n"
            return out
        monkeypatch.setattr(wc, "_nmcli_available", lambda: True)
        monkeypatch.setattr(wc.subprocess, "run", run)

    def test_no_wireless_profile_means_not_configured(self, monkeypatch):
        self.nmcli(monkeypatch, "ethernet:no:1111\nloopback:yes:2222\n", {})
        assert wc.wifi_status() == wc.WifiStatus(False, None)

    def test_reports_the_network_name_not_the_profile_name(self, monkeypatch):
        self.nmcli(monkeypatch, "802-11-wireless:yes:3333\n", {"3333": "Home"})
        assert wc.wifi_status() == wc.WifiStatus(True, "Home")

    def test_prefers_the_network_it_is_connected_to(self, monkeypatch):
        self.nmcli(monkeypatch, "802-11-wireless:no:3333\n802-11-wireless:yes:4444\n",
                   {"3333": "Old", "4444": "Current"})
        assert wc.wifi_status().ssid == "Current"

    def test_network_names_with_colons_survive(self, monkeypatch):
        self.nmcli(monkeypatch, "802-11-wireless:yes:3333\n", {"3333": "Cafe\\: upstairs"})
        assert wc.wifi_status().ssid == "Cafe: upstairs"

    def test_configured_even_when_the_name_cannot_be_read(self, monkeypatch):
        def run(cmd, **kwargs):
            if "802-11-wireless.ssid" in cmd:
                return MagicMock(returncode=10, stdout="", stderr="no such connection")
            return MagicMock(returncode=0, stdout="802-11-wireless:yes:3333\n", stderr="")
        monkeypatch.setattr(wc, "_nmcli_available", lambda: True)
        monkeypatch.setattr(wc.subprocess, "run", run)
        assert wc.wifi_status() == wc.WifiStatus(True, None)

    def test_without_network_manager_falls_back_to_the_plain_check(self, monkeypatch):
        monkeypatch.setattr(wc, "_nmcli_available", lambda: False)
        monkeypatch.setattr(wc, "is_wifi_configured", lambda: True)
        assert wc.wifi_status() == wc.WifiStatus(True, None)


class TestLeftoverWpaSupplicantFile:
    """
    A stick that once used wpa_supplicant keeps /etc/wpa_supplicant/
    wpa_supplicant.conf with its old network in it. NetworkManager does not
    read that file, so it must not make a stick without WiFi look set up:
    after a factory reset such a stick never asked for a network.
    """

    LEFTOVER = 'country=US\n\nnetwork={\n\tssid="Old"\n\tpsk=abc\n}\n'

    @pytest.fixture
    def leftover(self, monkeypatch, tmp_path):
        conf = tmp_path / "wpa_supplicant.conf"
        conf.write_text(self.LEFTOVER)
        monkeypatch.setattr(wc, "WPA_SUPPLICANT_CONF", conf)
        monkeypatch.setattr(wc, "WPA_SUPPLICANT_CONF_ALT", tmp_path / "none.conf")
        return conf

    @staticmethod
    def nmcli(monkeypatch, stdout, returncode=0):
        monkeypatch.setattr(wc, "_nmcli_available", lambda: True)
        monkeypatch.setattr(wc.subprocess, "run",
                            lambda cmd, **kw: MagicMock(returncode=returncode, stdout=stdout, stderr=""))

    def test_networkmanager_without_a_wifi_profile_means_not_configured(self, monkeypatch, leftover):
        self.nmcli(monkeypatch, "802-3-ethernet:netplan-eth0\nloopback:lo\n")
        assert wc.is_wifi_configured() is False

    def test_the_app_is_told_the_stick_has_no_wifi(self, monkeypatch, leftover):
        self.nmcli(monkeypatch, "802-3-ethernet:no:1111\n")
        assert wc.wifi_status() == wc.WifiStatus(False, None)

    def test_the_file_still_counts_on_a_system_without_networkmanager(self, monkeypatch, leftover):
        monkeypatch.setattr(wc, "_nmcli_available", lambda: False)
        assert wc.is_wifi_configured() is True

    def test_the_file_still_counts_when_networkmanager_cannot_answer(self, monkeypatch, leftover):
        self.nmcli(monkeypatch, "", returncode=8)
        assert wc.is_wifi_configured() is True
