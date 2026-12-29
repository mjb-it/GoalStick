import json
import subprocess
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.modules['nhlpy'] = MagicMock()

import StickCheck.auto_update as au

PREV = "a" * 40
TARGET = "b" * 40


def result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def state_path(temp_dir, monkeypatch):
    path = temp_dir / "update_state.json"
    monkeypatch.setattr(au, "UPDATE_STATE_PATH", path)
    monkeypatch.setattr(au, "OVERLAY_REENABLE_MARKER", temp_dir / ".overlay-reenable")
    monkeypatch.setattr(au, "ALLOWED_SIGNERS_FILE", temp_dir / "no-signers")
    return path


class FakeGit:
    """Answers the git commands update_code/updates_available issue."""

    def __init__(self, behind=1, fetch_ok=True, head=PREV, upstream=TARGET):
        self.calls = []
        self.behind = behind
        self.fetch_ok = fetch_ok
        self.head = head
        self.upstream = upstream

    def __call__(self, args, timeout=30):
        self.calls.append(list(args))
        if args[:2] == ["remote", "get-url"]:
            return result(stdout="https://github.com/example/GoalStick.git\n")
        if args[0] == "fetch":
            return result(returncode=0 if self.fetch_ok else 1, stderr="no network")
        if "@{u}" in args:
            return result(stdout="origin/main\n")
        if args[:2] == ["rev-parse", "HEAD"]:
            return result(stdout=self.head + "\n")
        if args[:2] == ["rev-parse", "origin/main"]:
            return result(stdout=self.upstream + "\n")
        if args[0] == "rev-list":
            return result(stdout=f"{self.behind}\n")
        return result()


class TestUpdatesAvailable:
    def test_none_when_fetch_fails(self, monkeypatch):
        monkeypatch.setattr(au, "_git", FakeGit(fetch_ok=False))
        assert au.updates_available() is None
        assert au.check_for_updates() is False

    def test_true_when_behind(self, monkeypatch):
        monkeypatch.setattr(au, "_git", FakeGit(behind=2))
        assert au.updates_available() is True

    def test_false_when_up_to_date(self, monkeypatch):
        monkeypatch.setattr(au, "_git", FakeGit(behind=0))
        assert au.updates_available() is False

    def test_commit_that_was_rolled_back_is_not_offered_again(self, monkeypatch, state_path):
        state_path.write_text(json.dumps({"bad_commit": TARGET}))
        monkeypatch.setattr(au, "_git", FakeGit(behind=1))
        assert au.updates_available() is False

    def test_newer_commit_after_a_bad_one_is_offered(self, monkeypatch, state_path):
        state_path.write_text(json.dumps({"bad_commit": "c" * 40}))
        monkeypatch.setattr(au, "_git", FakeGit(behind=1))
        assert au.updates_available() is True


class TestUpdateCode:
    def test_success_records_pending_update_for_the_guard(self, monkeypatch, state_path):
        monkeypatch.setattr(au, "_git", FakeGit())
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: result())
        assert au.update_code() is True
        pending = json.loads(state_path.read_text())["pending"]
        assert pending["previous"] == PREV
        assert pending["target"] == TARGET
        assert pending["starts"] == 0

    def test_pip_failure_rolls_the_checkout_back(self, monkeypatch, state_path):
        git = FakeGit()
        monkeypatch.setattr(au, "_git", git)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: result(returncode=1, stderr="boom"))
        assert au.update_code() is False
        assert ["reset", "--keep", PREV] in git.calls
        assert not state_path.exists() or "pending" not in json.loads(state_path.read_text())

    def test_installs_runtime_extras_not_dev(self, monkeypatch):
        cmds = []
        monkeypatch.setattr(au, "_git", FakeGit())
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or result())
        au.update_code()
        pip_cmd = next(c for c in cmds if "install" in c)
        assert "PythonSrc[rpi]" in pip_cmd
        assert "PythonSrc[dev]" not in pip_cmd

    def test_mark_update_healthy_clears_pending(self, state_path, monkeypatch):
        monkeypatch.setattr(au, "_git", FakeGit(head=TARGET))
        state_path.write_text(json.dumps({"pending": {"previous": PREV, "target": TARGET, "starts": 1},
                                          "last_code_check": "2026-12-28"}))
        au.mark_update_healthy()
        state = json.loads(state_path.read_text())
        assert "pending" not in state
        assert state["last_code_check"] == "2026-12-28"

    def test_running_the_old_code_does_not_confirm_the_new(self, state_path, monkeypatch):
        # On a read-only device a rollback only changes the copy in RAM. The
        # old code then runs happily, but the commit on the SD card is still
        # the bad one: its record must stay so the next boot rolls back again.
        monkeypatch.setattr(au, "_git", FakeGit(head=PREV))
        state_path.write_text(json.dumps({"pending": {"previous": PREV, "target": TARGET, "starts": 3}}))
        au.mark_update_healthy()
        assert json.loads(state_path.read_text())["pending"]["target"] == TARGET

    def test_mark_update_healthy_without_state_is_harmless(self, state_path):
        au.mark_update_healthy()
        assert not state_path.exists()


class TestSchedulingState:
    def test_code_check_due_once_per_day(self):
        today = date(2026, 12, 28)
        assert au.code_check_due(today) is True
        au.record_code_check(today)
        assert au.code_check_due(today) is False
        assert au.code_check_due(date(2026, 12, 29)) is True

    def test_system_update_due_weekly(self):
        now = 1_800_000_000.0
        assert au.system_update_due(now) is True
        au.record_system_update(now)
        assert au.system_update_due(now + 6 * 86400) is False
        assert au.system_update_due(now + 7 * 86400 + 1) is True

    def test_clock_going_backwards_does_not_block_updates_forever(self):
        au.record_system_update(1_800_000_000.0)
        assert au.system_update_due(1_700_000_000.0) is True

    def test_corrupt_state_means_due(self, state_path):
        state_path.write_text("{not json")
        assert au.code_check_due(date(2026, 12, 28)) is True


class TestOverlay:
    def test_disable_refuses_without_overlayroot_chroot(self, monkeypatch):
        # Writing /etc/overlayroot.conf from inside the overlay lands in RAM;
        # rebooting after that would loop forever.
        monkeypatch.setattr(au, "is_overlay_active", lambda: True)
        monkeypatch.setattr(au.shutil, "which", lambda name: None)
        ran = []
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: ran.append(cmd) or result())
        assert au.disable_overlay_for_update() is False
        assert ran == []

    def test_disable_edits_the_lower_filesystem(self, monkeypatch):
        monkeypatch.setattr(au, "is_overlay_active", lambda: True)
        monkeypatch.setattr(au.shutil, "which", lambda name: "/usr/sbin/" + name)
        monkeypatch.setattr(au.os.path, "ismount", lambda p: False)
        ran = []
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: ran.append(cmd) or result())
        assert au.disable_overlay_for_update() is True
        assert ran[0][:2] == ["sudo", "overlayroot-chroot"]
        assert "overlayroot.conf" in ran[0][-1]
        assert ".overlay-reenable" in ran[0][-1]

    def test_disable_reports_failure(self, monkeypatch):
        monkeypatch.setattr(au, "is_overlay_active", lambda: True)
        monkeypatch.setattr(au.shutil, "which", lambda name: "/usr/sbin/" + name)
        monkeypatch.setattr(au.os.path, "ismount", lambda p: False)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: result(returncode=1, stderr="ro"))
        assert au.disable_overlay_for_update() is False

    def test_reenable_marker_round_trip(self, temp_dir):
        assert au.overlay_reenable_pending() is False
        (temp_dir / ".overlay-reenable").write_text("")
        assert au.overlay_reenable_pending() is True
        au.clear_overlay_reenable()
        assert au.overlay_reenable_pending() is False


class TestSystemUpdates:
    def test_runs_outside_the_service_cgroup_when_possible(self, monkeypatch):
        cmds = []
        monkeypatch.setattr(au.shutil, "which", lambda name: "/usr/bin/" + name)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or result())
        assert au.run_system_updates() is True
        assert cmds[0][0] == "systemd-run"
        assert "--wait" in cmds[0]
        assert "dpkg --configure -a" in cmds[0][-1]

    def test_falls_back_to_direct_apt(self, monkeypatch):
        cmds = []
        monkeypatch.setattr(au.shutil, "which", lambda name: None)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or result())
        assert au.run_system_updates() is True
        assert cmds[0][0] != "systemd-run"

    def test_failure_is_reported(self, monkeypatch):
        monkeypatch.setattr(au.shutil, "which", lambda name: None)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: result(returncode=100, stderr="E: lock"))
        assert au.run_system_updates() is False


class TestServiceUnit:
    def test_render_replaces_install_dir(self, temp_dir):
        template = temp_dir / "goalstick.service"
        template.write_text("ExecStart=__INSTALL_DIR__/.venv/bin/python main.py\n")
        assert au.render_service_unit(template, "/opt/goalstick") == "ExecStart=/opt/goalstick/.venv/bin/python main.py\n"

    def test_refresh_skips_when_unchanged(self, temp_dir, monkeypatch):
        template = temp_dir / "goalstick.service"
        template.write_text("X=__INSTALL_DIR__\n")
        installed = temp_dir / "installed.service"
        installed.write_text("X=/opt/goalstick\n")
        ran = []
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: ran.append(cmd) or result())
        assert au.refresh_service_unit(template, installed, "/opt/goalstick") is False
        assert ran == []

    def test_refresh_installs_changed_unit_and_reloads(self, temp_dir, monkeypatch):
        template = temp_dir / "goalstick.service"
        template.write_text("X=__INSTALL_DIR__\nY=2\n")
        installed = temp_dir / "installed.service"
        installed.write_text("X=/opt/goalstick\n")
        ran = []
        monkeypatch.setattr(au.shutil, "which", lambda name: None)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: ran.append(cmd) or result())
        assert au.refresh_service_unit(template, installed, "/opt/goalstick") is True
        assert installed.read_text() == "X=/opt/goalstick\nY=2\n"
        assert ["sudo", "systemctl", "daemon-reload"] in ran

    def test_refresh_never_installs_on_a_missing_installed_unit(self, temp_dir, monkeypatch):
        # A developer checkout has no installed unit; do not create one.
        template = temp_dir / "goalstick.service"
        template.write_text("X=__INSTALL_DIR__\n")
        assert au.refresh_service_unit(template, temp_dir / "absent.service", "/opt/goalstick") is False
        assert not (temp_dir / "absent.service").exists()


class TestBluetoothCompat:
    """bluetoothd needs --compat for sdptool; a bluez upgrade replaces the packaged unit."""

    PACKAGED = "[Service]\nType=dbus\nExecStart=/usr/libexec/bluetooth/bluetoothd\nNotifyAccess=main\n"

    def setup(self, temp_dir, monkeypatch, packaged=PACKAGED):
        unit = temp_dir / "bluetooth.service"
        if packaged is not None:
            unit.write_text(packaged)
        dropin = temp_dir / "bluetooth.service.d" / "goalstick-compat.conf"
        ran = []
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: ran.append(cmd) or result())
        return unit, dropin, ran

    def test_writes_a_drop_in_that_survives_package_upgrades(self, temp_dir, monkeypatch):
        unit, dropin, ran = self.setup(temp_dir, monkeypatch)
        assert au.ensure_bluetooth_compat(unit, dropin) is True
        assert dropin.read_text() == (
            "[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd --compat\n")
        assert ["sudo", "systemctl", "daemon-reload"] in ran

    def test_restarts_bluetooth_when_compat_had_already_been_lost(self, temp_dir, monkeypatch):
        unit, dropin, ran = self.setup(temp_dir, monkeypatch)
        au.ensure_bluetooth_compat(unit, dropin)
        assert ["sudo", "systemctl", "restart", "bluetooth"] in ran

    @pytest.mark.parametrize("flag", ["--compat", "-C"])
    def test_does_not_restart_bluetooth_when_compat_is_still_in_effect(self, temp_dir, monkeypatch, flag):
        # Older installs edited the packaged unit in place. The drop-in is
        # still wanted (the edit dies with the next upgrade) but nothing
        # needs restarting, and the flag must not be doubled.
        packaged = self.PACKAGED.replace("bluetoothd\n", f"bluetoothd {flag}\n")
        unit, dropin, ran = self.setup(temp_dir, monkeypatch, packaged)
        assert au.ensure_bluetooth_compat(unit, dropin) is True
        assert "ExecStart=/usr/libexec/bluetooth/bluetoothd --compat\n" in dropin.read_text()
        assert ["sudo", "systemctl", "restart", "bluetooth"] not in ran

    def test_existing_drop_in_is_left_alone(self, temp_dir, monkeypatch):
        unit, dropin, ran = self.setup(temp_dir, monkeypatch)
        dropin.parent.mkdir()
        dropin.write_text("[Service]\nExecStart=\nExecStart=/custom/bluetoothd --compat --debug\n")
        assert au.ensure_bluetooth_compat(unit, dropin) is False
        assert "--debug" in dropin.read_text()
        assert ran == []

    def test_does_nothing_without_bluez(self, temp_dir, monkeypatch):
        unit, dropin, ran = self.setup(temp_dir, monkeypatch, packaged=None)
        assert au.ensure_bluetooth_compat(unit, dropin) is False
        assert not dropin.exists() and ran == []

    def test_does_nothing_when_the_unit_cannot_be_understood(self, temp_dir, monkeypatch):
        unit, dropin, ran = self.setup(temp_dir, monkeypatch, "[Service]\nType=dbus\n")
        assert au.ensure_bluetooth_compat(unit, dropin) is False
        assert not dropin.exists() and ran == []


class TestInstallFixups:
    def test_unit_of_another_install_is_left_alone(self, temp_dir, monkeypatch):
        # Running main.py from a developer checkout on a Pi must not point
        # the installed service at that checkout.
        template = temp_dir / "goalstick.service"
        template.write_text("WorkingDirectory=__INSTALL_DIR__/PythonSrc\nY=2\n")
        installed = temp_dir / "installed.service"
        installed.write_text("WorkingDirectory=/opt/goalstick/PythonSrc\n")
        monkeypatch.setattr(au.shutil, "which", lambda name: None)
        monkeypatch.setattr(au.subprocess, "run", lambda cmd, **k: result())
        assert au.refresh_service_unit(template, installed, "/home/pi/GoalStick") is False
        assert installed.read_text() == "WorkingDirectory=/opt/goalstick/PythonSrc\n"

    def test_fixups_run_both_and_survive_errors(self, monkeypatch):
        ran = []

        def broken():
            ran.append("unit")
            raise RuntimeError("boom")

        monkeypatch.setattr(au, "refresh_service_unit", broken)
        monkeypatch.setattr(au, "ensure_bluetooth_compat", lambda: ran.append("bluetooth") or False)
        au.apply_install_fixups()
        assert ran == ["unit", "bluetooth"]


class TestUpdateOnADeployedCheckout:
    """
    `make deploy` marks every script executable, including ones the
    repository tracks as plain files. To git that is a local change, and a
    fast-forward that touches such a file was refused: the stick stayed on
    its old code with a daily "Git fast-forward failed" in the log.
    """

    @staticmethod
    def git(cwd, *args):
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=cwd, capture_output=True, text=True,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    @pytest.fixture
    def checkout(self, tmp_path, monkeypatch):
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        self.git(upstream, "init", "-q", "-b", "main")
        (upstream / "setup.sh").write_text("echo one\n")
        self.git(upstream, "add", ".")
        self.git(upstream, "commit", "-q", "-m", "one")

        stick = tmp_path / "stick"
        self.git(tmp_path, "clone", "-q", str(upstream), str(stick))
        self.git(stick, "config", "core.fileMode", "true")
        (stick / "setup.sh").chmod(0o755)  # what `make deploy` does

        (upstream / "setup.sh").write_text("echo two\n")
        self.git(upstream, "commit", "-q", "-am", "two")
        self.git(stick, "fetch", "-q")

        monkeypatch.setattr(au, "get_install_dir", lambda: stick)
        return stick

    def test_update_is_not_blocked_by_a_script_made_executable(self, checkout):
        merged = au._git(["merge", "--ff-only", "origin/main"])

        assert merged.returncode == 0, merged.stderr
        assert (checkout / "setup.sh").read_text() == "echo two\n"

    def test_a_real_local_edit_still_blocks_the_update(self, checkout):
        (checkout / "setup.sh").write_text("echo mine\n")

        merged = au._git(["merge", "--ff-only", "origin/main"])

        assert merged.returncode != 0
        assert (checkout / "setup.sh").read_text() == "echo mine\n"
