import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Optional

from .system_files import atomic_write_text, write_system_file

log = logging.getLogger(__name__)

# Bookkeeping shared with update_guard.py (which must not import this
# package): when updates last ran, and the update awaiting confirmation.
UPDATE_STATE_PATH = Path("/etc/goalstick/update_state.json")
# Present while the device is booted read-write to take an update; tells the
# next start to turn the read-only overlay back on.
OVERLAY_REENABLE_MARKER = Path("/etc/goalstick/.overlay-reenable")
OVERLAY_CONF_ENABLED = 'overlayroot="tmpfs:swap=1,recurse=0"'
SYSTEM_UPDATE_INTERVAL_DAYS = 7
BLUETOOTH_PACKAGED_UNIT = Path("/lib/systemd/system/bluetooth.service")
BLUETOOTH_COMPAT_DROPIN = Path("/etc/systemd/system/bluetooth.service.d/goalstick-compat.conf")
INSTALLED_UNIT_PATH = Path("/etc/systemd/system/goalstick.service")

# While this file exists the device takes no updates at all: no new GoalStick
# code and no system packages. For a stick that is being worked on:
#   sudo touch /etc/goalstick/hold-updates     (and rm to let updates resume)
UPDATE_HOLD_PATH = Path("/etc/goalstick/hold-updates")


def updates_held() -> bool:
    return UPDATE_HOLD_PATH.exists()


def _load_state() -> dict:
    try:
        data = json.loads(UPDATE_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        atomic_write_text(UPDATE_STATE_PATH, json.dumps(state), mode=0o644)
    except OSError as e:
        log.warning(f"Could not save update state: {e}")


def code_check_due(today: Optional[date] = None) -> bool:
    """True until a check for new code has completed today."""
    today = today or date.today()
    return _load_state().get("last_code_check") != today.isoformat()


def record_code_check(today: Optional[date] = None) -> None:
    today = today or date.today()
    state = _load_state()
    state["last_code_check"] = today.isoformat()
    _save_state(state)


def system_update_due(now: Optional[float] = None) -> bool:
    """True when system packages were last upgraded a week or more ago."""
    now = time.time() if now is None else now
    try:
        last = float(_load_state().get("last_system_update", 0))
    except (TypeError, ValueError):
        last = 0.0
    # A last-run time in the future means the clock was wrong when it was
    # recorded; do not let that block updates.
    return last > now or now - last >= SYSTEM_UPDATE_INTERVAL_DAYS * 86400


def record_system_update(now: Optional[float] = None) -> None:
    state = _load_state()
    state["last_system_update"] = time.time() if now is None else now
    _save_state(state)


def mark_update_healthy() -> None:
    """The service stayed up on the new code: stop update_guard counting starts."""
    state = _load_state()
    pending = state.get("pending")
    if not isinstance(pending, dict):
        return
    target = str(pending.get("target", ""))
    try:
        head = _git(["rev-parse", "HEAD"]).stdout.strip()
    except Exception:
        head = ""
    if head and target and head != target:
        # We are running something else: update_guard rolled the update back
        # in RAM on a read-only device. The SD card still holds the bad
        # commit, so its record has to stay.
        log.warning(f"Running {head[:10]}, not the pending update {target[:10]} - leaving it unconfirmed")
        return
    del state["pending"]
    _save_state(state)
    log.info(f"Update to {target[:10]} confirmed healthy")


def get_install_dir() -> Path:
    """Get the GoalStick installation directory."""
    # This file is in PythonSrc/StickCheck/, so go up two levels
    return Path(__file__).parent.parent.parent


def is_overlay_active() -> bool:
    """Check if the system is running with an overlay filesystem."""
    try:
        with open("/proc/mounts", "r") as f:
            return "overlayroot" in f.read()
    except Exception:
        return False


def overlay_reenable_pending() -> bool:
    return OVERLAY_REENABLE_MARKER.exists()


def clear_overlay_reenable() -> None:
    try:
        OVERLAY_REENABLE_MARKER.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning(f"Could not remove {OVERLAY_REENABLE_MARKER}: {e}")


def disable_overlay_for_update() -> bool:
    """
    Turn the read-only overlay off for the next boot so an update can be
    written to the SD card, and leave a marker so that boot turns it back on.

    With the overlay active, /etc/overlayroot.conf as seen by this process
    lives in RAM: a change made there is gone after the reboot, and rebooting
    on the strength of it would loop forever. The change is therefore made on
    the real root filesystem through overlayroot-chroot.

    Returns True only if the next boot will be read-write.
    """
    if not is_overlay_active():
        return False

    if not shutil.which("overlayroot-chroot"):
        log.error("Cannot update: overlayroot-chroot not found, so the read-only overlay cannot be turned off")
        return False

    script = "echo 'overlayroot=\"\"' > /etc/overlayroot.conf"
    try:
        if os.path.ismount("/persistent"):
            # Persistent storage is a real filesystem: the marker can be
            # written from here and will be visible after the reboot.
            atomic_write_text(OVERLAY_REENABLE_MARKER, "", mode=0o644)
        else:
            # Older installs keep /persistent on the root filesystem, where
            # only a write to the lower layer survives.
            script += (
                "; d=/etc/goalstick"
                "; [ -d /persistent/goalstick ] && d=/persistent/goalstick"
                f'; mkdir -p "$d" && touch "$d/{OVERLAY_REENABLE_MARKER.name}"'
            )

        log.info("Disabling overlay filesystem for update...")
        result = subprocess.run(
            ["sudo", "overlayroot-chroot", "sh", "-c", script],
            capture_output=True,
            text=True,
            timeout=60
        )
        if result.returncode == 0:
            log.info("Overlay disabled - reboot required to apply updates")
            return True
        log.error(f"Failed to disable overlay: {str(result.stderr).strip()}")
    except Exception as e:
        log.error(f"Error disabling overlay: {e}")

    clear_overlay_reenable()
    return False


def enable_overlay_after_update() -> bool:
    """Re-enable overlay filesystem after updates are applied (root must be read-write)."""
    if is_overlay_active():
        log.error("Cannot re-enable overlay from inside the overlay")
        return False
    log.info("Re-enabling overlay filesystem...")
    if write_system_file(Path("/etc/overlayroot.conf"), OVERLAY_CONF_ENABLED + "\n", mode=0o644):
        log.info("Overlay re-enabled - will activate on next reboot")
        return True
    log.error("Failed to re-enable overlay")
    return False


# Only update from an HTTPS remote. The repository is public so there is no
# credential at stake, but refusing plaintext/git:// transports prevents a
# trivial on-path substitution of the code that will run as root.
ALLOWED_REMOTE_PREFIXES = ("https://",)

# Optional: if this file exists, every update must be signed by one of the
# listed SSH keys (git "allowed signers" format). Create it with e.g.
#   echo "you@example.com ssh-ed25519 AAAA..." | sudo tee /etc/goalstick/update-allowed-signers
# and sign your commits (git config gpg.format ssh; commit.gpgsign true).
ALLOWED_SIGNERS_FILE = Path("/etc/goalstick/update-allowed-signers")


def _git(args: list, timeout: int = 30) -> subprocess.CompletedProcess:
    # core.fileMode=false: a tracked script that was made executable on the
    # device (`make deploy` does that to every script) is not a local change.
    # Otherwise git refuses any fast-forward that touches such a file.
    return subprocess.run(
        ["git", "-c", "core.fileMode=false", *args],
        cwd=get_install_dir(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _current_branch() -> Optional[str]:
    result = _git(["rev-parse", "--abbrev-ref", "HEAD"])
    if result.returncode != 0:
        return None
    branch = result.stdout.strip()
    return branch if branch and branch != "HEAD" else None


def _upstream_ref() -> Optional[str]:
    result = _git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _remote_url_allowed() -> bool:
    result = _git(["remote", "get-url", "origin"])
    if result.returncode != 0:
        log.warning("Auto-update: no 'origin' remote configured")
        return False
    url = result.stdout.strip()
    if not url.startswith(ALLOWED_REMOTE_PREFIXES):
        log.error(f"Auto-update refused: remote URL is not HTTPS ({url})")
        return False
    return True


def _verify_commit_signature(ref: str) -> bool:
    """
    Verify `ref` is signed by an allowed signer when the allowed-signers file
    is present. Returns True when verification is not configured.
    """
    if not ALLOWED_SIGNERS_FILE.exists():
        return True
    result = _git([
        "-c", "gpg.format=ssh",
        "-c", f"gpg.ssh.allowedSignersFile={ALLOWED_SIGNERS_FILE}",
        "verify-commit", ref,
    ])
    if result.returncode != 0:
        log.error(f"Auto-update refused: {ref} is not signed by an allowed key: {result.stderr.strip()}")
        return False
    log.info(f"Verified signature on {ref}")
    return True


def updates_available() -> Optional[bool]:
    """
    Fetch and compare with the tracked upstream branch.

    Returns True if there are new commits to install, False if there are
    none, and None if that could not be determined (no network, no upstream).
    None means "ask again later", not "up to date".
    """
    try:
        if not _remote_url_allowed():
            return None

        result = _git(["fetch", "--prune"], timeout=60)
        if result.returncode != 0:
            log.warning(f"Git fetch failed: {result.stderr.strip()}")
            return None

        upstream = _upstream_ref()
        if not upstream:
            log.warning("Auto-update: current branch has no upstream")
            return None

        # Behind if upstream has commits that HEAD does not.
        result = _git(["rev-list", "--count", f"HEAD..{upstream}"])
        if result.returncode != 0:
            return None
        behind = int(result.stdout.strip() or "0")
        if not behind:
            return False

        bad_commit = _load_state().get("bad_commit")
        if bad_commit and _git(["rev-parse", upstream]).stdout.strip() == bad_commit:
            log.warning(f"Auto-update: {upstream} is still at {bad_commit[:10]}, which was rolled back - skipping")
            return False

        log.info(f"Auto-update: {behind} new commit(s) available on {upstream}")
        return True

    except Exception as e:
        log.error(f"Error checking for updates: {e}")
        return None


def check_for_updates() -> bool:
    """True if updates are known to be available on the tracked upstream branch."""
    return updates_available() is True


def update_code() -> bool:
    """
    Fast-forward to the upstream branch and reinstall the package.
    Returns True if successful.
    """
    install_dir = get_install_dir()
    venv_pip = install_dir / ".venv" / "bin" / "pip"

    try:
        if not _remote_url_allowed():
            return False

        upstream = _upstream_ref()
        if not upstream:
            log.error("Auto-update: current branch has no upstream")
            return False

        before = _git(["rev-parse", "HEAD"]).stdout.strip()
        target = _git(["rev-parse", upstream]).stdout.strip()
        if not target:
            log.error("Auto-update: could not resolve upstream commit")
            return False

        if before == target:
            log.info("Code is already up to date")
            return True

        if not _verify_commit_signature(target):
            return False

        # Refuse anything that is not a pure fast-forward of our history.
        if _git(["merge-base", "--is-ancestor", "HEAD", target]).returncode != 0:
            log.error("Auto-update refused: upstream history has diverged (not a fast-forward)")
            return False

        log.info(f"Updating {before[:10]} -> {target[:10]} from {upstream}")
        result = _git(["merge", "--ff-only", target], timeout=120)
        if result.returncode != 0:
            log.error(f"Git fast-forward failed: {result.stderr.strip()}")
            return False

        # Reinstall package to pick up any dependency changes
        log.info("Reinstalling package...")
        try:
            result = subprocess.run(
                [str(venv_pip), "install", "-e", "PythonSrc[rpi]"],
                cwd=install_dir,
                capture_output=True,
                text=True,
                timeout=300
            )
            pip_error = None if result.returncode == 0 else str(result.stderr).strip()
        except Exception as e:
            pip_error = str(e)

        if pip_error is not None:
            # New code with old dependencies is worse than no update: go
            # back, so tomorrow's check sees the update again and retries.
            log.error(f"Pip install failed: {pip_error}")
            rollback = _git(["reset", "--keep", before], timeout=120)
            if rollback.returncode != 0:
                log.error(f"Could not roll back to {before[:10]}: {rollback.stderr.strip()}")
            else:
                log.info(f"Rolled back to {before[:10]}")
            return False

        # update_guard.py rolls back to `before` if the service does not
        # stay up on the new code.
        state = _load_state()
        state["pending"] = {"previous": before, "target": target, "starts": 0}
        state.pop("bad_commit", None)
        _save_state(state)

        log.info("Code update complete!")
        return True

    except Exception as e:
        log.error(f"Error updating code: {e}")
        return False


def render_service_unit(template_path: Path, install_dir) -> str:
    return Path(template_path).read_text(encoding="utf-8").replace("__INSTALL_DIR__", str(install_dir))


def refresh_service_unit(template_path: Optional[Path] = None,
                         installed_path: Optional[Path] = None,
                         install_dir: Optional[Path] = None) -> bool:
    """
    Reinstall the systemd unit when the template in the repository changed,
    so unit fixes reach devices that only ever auto-update.

    Returns True if a new unit was installed. A unit that systemd-analyze
    rejects is not installed.
    """
    install_dir = install_dir or get_install_dir()
    template_path = template_path or (Path(install_dir) / "PythonSrc" / "goalstick.service")
    installed_path = installed_path or INSTALLED_UNIT_PATH

    try:
        if not installed_path.exists():
            return False  # not a deployed device
        rendered = render_service_unit(template_path, install_dir)
        installed = installed_path.read_text(encoding="utf-8")
        if installed == rendered:
            return False
        if str(install_dir) not in installed:
            # The installed service runs some other copy of the code (this
            # is a developer checkout on a deployed Pi). Leave it alone.
            return False

        if shutil.which("systemd-analyze"):
            with tempfile.TemporaryDirectory() as tmp:
                candidate = Path(tmp) / "goalstick.service"
                candidate.write_text(rendered, encoding="utf-8")
                check = subprocess.run(["systemd-analyze", "verify", str(candidate)],
                                       capture_output=True, text=True, timeout=60)
            if check.returncode != 0:
                log.error(f"New service unit failed verification - keeping the installed one: "
                          f"{str(check.stderr).strip()}")
                return False

        if not write_system_file(installed_path, rendered, mode=0o644):
            return False
        subprocess.run(["sudo", "systemctl", "daemon-reload"], capture_output=True, text=True, timeout=60)
        log.info("Installed updated systemd unit")
        return True
    except Exception as e:
        log.error(f"Could not refresh service unit: {e}")
        return False


def ensure_bluetooth_compat(packaged_unit: Optional[Path] = None,
                            dropin_path: Optional[Path] = None) -> bool:
    """
    Make bluetoothd's --compat flag (needed for `sdptool`, which registers
    the serial port service) survive package upgrades.

    Earlier installs added the flag by editing the packaged unit file, which
    the next bluez upgrade silently replaces - after which the app can no
    longer find the stick. A systemd drop-in is not touched by upgrades.

    Returns True if a drop-in was written.
    """
    packaged_unit = packaged_unit or BLUETOOTH_PACKAGED_UNIT
    dropin_path = dropin_path or BLUETOOTH_COMPAT_DROPIN
    try:
        if dropin_path.exists() or not packaged_unit.exists():
            return False
        exec_start = None
        for line in packaged_unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("ExecStart=") and line[len("ExecStart="):].strip():
                exec_start = line[len("ExecStart="):].split()
                break
        if not exec_start:
            log.warning("Could not find bluetoothd's ExecStart - not adding --compat drop-in")
            return False

        had_compat = any(arg in ("--compat", "-C") for arg in exec_start[1:])
        content = f"[Service]\nExecStart=\nExecStart={exec_start[0]} --compat\n"
        if not write_system_file(dropin_path, content, mode=0o644):
            return False
        subprocess.run(["sudo", "systemctl", "daemon-reload"], capture_output=True, text=True, timeout=60)
        log.info("Installed bluetoothd --compat drop-in")
        if not had_compat:
            # The running bluetoothd was started without it.
            log.warning("bluetoothd had lost --compat - restarting it")
            subprocess.run(["sudo", "systemctl", "restart", "bluetooth"],
                           capture_output=True, text=True, timeout=60)
        return True
    except Exception as e:
        log.error(f"Could not install bluetoothd --compat drop-in: {e}")
        return False


def apply_install_fixups() -> None:
    """
    Bring the parts of the installation that live outside the checkout (the
    systemd unit, the bluetoothd drop-in) in line with the running code.

    Run at every service start as well as after an update: the update that
    brings in a new version is carried out by the previous version's code,
    which cannot know what the new one needs. Both steps do nothing when
    there is nothing to change.
    """
    for step in (refresh_service_unit, ensure_bluetooth_compat):
        try:
            step()
        except Exception as e:
            log.error(f"Install fixup {getattr(step, '__name__', step)} failed: {e}")


def update_and_restart() -> None:
    """
    Update code and restart the service.
    This function does not return if successful.
    """
    if update_code():
        log.info("Restarting service to apply updates...")
        subprocess.run(
            ["sudo", "systemctl", "restart", "goalstick"],
            capture_output=True,
            text=True
        )
        # If we get here, the restart failed
        log.error("Service restart may have failed")


def check_esp32_changes() -> bool:
    """
    Check if ESP32 code has changed in the latest update.
    Returns True if ESP32 code was modified.
    """
    install_dir = get_install_dir()
    
    try:
        # Check what files changed in the last pull
        result = subprocess.run(
            ["git", "diff", "--name-only", "HEAD@{1}", "HEAD"],
            cwd=install_dir,
            capture_output=True,
            text=True,
            timeout=10
        )
        
        if result.returncode != 0:
            log.warning("Could not check ESP32 changes")
            return False
        
        # Check if any .ino files changed
        changed_files = result.stdout.strip().split('\n')
        return any('.ino' in f for f in changed_files)
        
    except Exception as e:
        log.error(f"Error checking ESP32 changes: {e}")
        return False


def update_esp32_firmware() -> bool:
    """
    Compile and upload ESP32 firmware using arduino-cli.
    Returns True if successful.
    """
    install_dir = get_install_dir()
    sketch_path = install_dir / "ESP32" / "hockey_stick_light_controller_copy_20260131123701" / "hockey_stick_light_controller"
    
    if not sketch_path.exists():
        log.error(f"ESP32 sketch not found at {sketch_path}")
        return False
    
    try:
        import RPi.GPIO as GPIO
        
        # GPIO pins for ESP32 bootloader control
        BOOT_PIN = 13   # Pi GPIO13 -> ESP32 D9 (GPIO9)
        RESET_PIN = 27  # Pi GPIO27 -> ESP32 D0 (EN)
        
        log.info("Compiling ESP32 firmware...")
        
        # Compile the sketch
        result = subprocess.run(
            ["arduino-cli", "compile", "--fqbn", "esp32:esp32:XIAO_ESP32C3", str(sketch_path)],
            capture_output=True,
            text=True,
            timeout=300
        )
        
        if result.returncode != 0:
            log.error(f"ESP32 compile failed: {result.stderr}")
            return False
        
        log.info("ESP32 compile successful")
        
        # Enter bootloader mode
        log.info("Entering ESP32 bootloader mode...")
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(BOOT_PIN, GPIO.OUT)
        GPIO.setup(RESET_PIN, GPIO.OUT)
        
        # Bootloader entry sequence
        GPIO.output(BOOT_PIN, GPIO.LOW)   # Hold BOOT low
        time.sleep(0.1)
        GPIO.output(RESET_PIN, GPIO.LOW)  # Assert reset
        time.sleep(0.1)
        GPIO.output(RESET_PIN, GPIO.HIGH) # Release reset
        time.sleep(0.1)
        GPIO.output(BOOT_PIN, GPIO.HIGH)  # Release BOOT
        time.sleep(0.5)  # Wait for bootloader to be ready
        
        # Cleanup GPIO
        GPIO.cleanup([BOOT_PIN, RESET_PIN])
        
        # Upload to ESP32
        log.info("Uploading ESP32 firmware...")
        
        result = subprocess.run(
            ["arduino-cli", "upload", "--fqbn", "esp32:esp32:XIAO_ESP32C3", 
             "--port", "/dev/serial0", str(sketch_path)],
            capture_output=True,
            text=True,
            timeout=120
        )
        
        if result.returncode != 0:
            log.error(f"ESP32 upload failed: {result.stderr}")
            return False
        
        log.info("ESP32 firmware updated successfully")
        
        # Wait for ESP32 to reboot
        time.sleep(3)
        
        return True
        
    except subprocess.TimeoutExpired:
        log.error("ESP32 update timed out")
        return False
    except Exception as e:
        log.error(f"Error updating ESP32: {e}")
        return False


# Finish any interrupted dpkg run first, or every later upgrade fails.
_SYSTEM_UPDATE_SCRIPT = (
    "dpkg --configure -a"
    " && apt-get update -qq"
    " && apt-get upgrade -y -qq"
    " -o Dpkg::Options::=--force-confold -o Dpkg::Options::=--force-confdef"
)
_SYSTEM_UPDATE_UNIT = "goalstick-system-update"


def run_system_updates() -> bool:
    """
    Run system package updates (security patches).

    Where systemd-run is available the upgrade runs in its own transient
    unit: outside this service's memory and CPU limits, and not killed
    halfway through dpkg if the service restarts.

    Returns True if successful.
    """
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    if shutil.which("systemd-run"):
        cmd = ["systemd-run", "--wait", "--collect", "--quiet", "--pipe",
               f"--unit={_SYSTEM_UPDATE_UNIT}",
               "--setenv=DEBIAN_FRONTEND=noninteractive",
               "sh", "-c", _SYSTEM_UPDATE_SCRIPT]
    else:
        cmd = ["sudo", "sh", "-c", _SYSTEM_UPDATE_SCRIPT]

    try:
        log.info("Running system updates...")
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=2400  # 40 minutes max
        )
        if result.returncode != 0:
            log.warning(f"System update failed: {str(result.stderr).strip()[-500:]}")
            return False

        log.info("System updates complete")
        return True

    except subprocess.TimeoutExpired:
        log.error("System update timed out")
        return False
    except Exception as e:
        log.error(f"Error running system updates: {e}")
        return False
