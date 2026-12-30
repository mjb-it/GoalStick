import importlib
import sys
from unittest.mock import MagicMock

import pytest

sys.modules.setdefault('nhlpy', MagicMock())

# The package exports the function under the same name as the module.
fr = importlib.import_module("StickCheck.factory_reset")


class TestClearingWifi:
    @pytest.fixture
    def system(self, monkeypatch, tmp_path):
        """A stick with NetworkManager and a wpa_supplicant.conf from older software."""
        conf = tmp_path / "wpa_supplicant.conf"
        conf.write_text('country=US\n\nnetwork={\n\tssid="Old"\n\tpsk=abc\n}\n')
        commands, cleared = [], []

        def run(cmd, **kwargs):
            commands.append(cmd)
            out = MagicMock(returncode=0, stdout="", stderr="")
            if cmd[0] == "nmcli":
                out.stdout = "1111:802-11-wireless:Home\n2222:802-3-ethernet:netplan-eth0\n"
            return out

        monkeypatch.setattr(fr.shutil, "which", lambda name: "/usr/bin/" + name)
        monkeypatch.setattr(fr.subprocess, "run", run)
        monkeypatch.setattr(fr, "WPA_SUPPLICANT_CONF", conf)
        monkeypatch.setattr(fr, "clear_wpa_supplicant_networks", lambda: cleared.append(1) or True)
        return commands, cleared, conf

    def test_networkmanager_profiles_are_deleted(self, system):
        commands, _, _ = system
        assert fr._clear_wifi_config() is True
        assert ["sudo", "nmcli", "connection", "delete", "uuid", "1111"] in commands
        assert not any("2222" in cmd for cmd in commands)

    def test_an_old_wpa_supplicant_file_is_emptied_too(self, system):
        # It holds the old network's key, and a reset that leaves it behind
        # has not forgotten the WiFi.
        _, cleared, _ = system
        assert fr._clear_wifi_config() is True
        assert cleared == [1]

    def test_no_file_is_created_where_there_was_none(self, system):
        _, cleared, conf = system
        conf.unlink()
        assert fr._clear_wifi_config() is True
        assert cleared == []

    def test_reset_reports_failure_if_the_file_cannot_be_emptied(self, system, monkeypatch):
        monkeypatch.setattr(fr, "clear_wpa_supplicant_networks", lambda: False)
        assert fr._clear_wifi_config() is False
