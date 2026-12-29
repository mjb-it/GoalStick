"""
Roll back an auto-update that keeps the service from staying up.

After a successful update the service records the commit it came from in
/etc/goalstick/update_state.json ("pending"). Each service start counts
against that record; once the service has stayed up for a few minutes it
clears the record itself. If the record survives MAX_START_ATTEMPTS starts,
the update is treated as bad: the checkout is put back on the previous
commit and the bad commit is remembered so it is not installed again.

This file must keep working when the rest of the code does not, so it uses
only the standard library and never imports StickCheck. It runs from
ExecStartPre in the systemd unit and again at the top of main.py (for
devices whose installed unit predates the ExecStartPre line); the systemd
invocation ID stops one start being counted twice.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

STATE_PATH = Path("/etc/goalstick/update_state.json")
# This file lives in <install dir>/PythonSrc/.
INSTALL_DIR = Path(__file__).resolve().parent.parent
# Starts allowed with an unconfirmed update before it is rolled back.
MAX_START_ATTEMPTS = 3
# Cleared at every boot. Names the commit that was rolled back in RAM during
# this boot of a read-only (overlay) device.
RUNTIME_MARKER = Path("/run/goalstick-rolled-back")

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _log(message: str) -> None:
    print(f"update_guard: {message}", file=sys.stderr, flush=True)


def _load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, state: dict) -> None:
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(state))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _overlay_active() -> bool:
    try:
        return "overlayroot" in Path("/proc/mounts").read_text()
    except OSError:
        return False


def _read_marker(path: Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _reset_to(previous: str, install_dir: Path, run: Callable) -> bool:
    # --keep only touches files that differ between the two commits, which
    # suits the deployed tree (it holds only part of the repository).
    for mode in ("--keep", "--hard"):
        try:
            result = run(["git", "reset", mode, previous], cwd=str(install_dir),
                         capture_output=True, text=True, timeout=120)
        except Exception as e:
            _log(f"git reset {mode} could not run: {e}")
            continue
        if result.returncode == 0:
            return True
        _log(f"git reset {mode} failed: {str(result.stderr).strip()}")
    return False


def check_and_rollback(state_path: Path = STATE_PATH, install_dir: Path = INSTALL_DIR,
                       run: Callable = subprocess.run,
                       invocation_id: Optional[str] = None,
                       overlay_active: Optional[bool] = None,
                       runtime_marker: Path = RUNTIME_MARKER) -> str:
    """
    Count this start against a pending update and roll back if it has had
    too many. Returns "none", "counting", "rolled_back" or "rollback_failed".

    On a read-only (overlay) device the checkout can only be reset in RAM:
    the SD card keeps the bad commit until the next read-write boot. The
    record of the pending update is therefore kept, so that every boot rolls
    back again straight away, and a marker under /run stops later starts in
    the same boot from repeating it.
    """
    state = _load(state_path)
    pending = state.get("pending")
    if not isinstance(pending, dict):
        return "none"

    if overlay_active is None:
        overlay_active = _overlay_active()
    if overlay_active and pending.get("target") and _read_marker(runtime_marker) == pending.get("target"):
        return "none"  # already rolled back during this boot

    if invocation_id is None:
        invocation_id = os.environ.get("INVOCATION_ID")

    try:
        starts = int(pending.get("starts", 0))
    except (TypeError, ValueError):
        starts = 0

    if invocation_id and pending.get("last_invocation") == invocation_id:
        return "counting"  # this start was already counted

    if starts < MAX_START_ATTEMPTS:
        pending["starts"] = starts + 1
        pending["last_invocation"] = invocation_id
        try:
            _save(state_path, state)
        except OSError as e:
            _log(f"could not record start: {e}")
        return "counting"

    previous = pending.get("previous")
    target = pending.get("target")
    _log(f"update to {str(target)[:10]} did not stay up after {starts} starts - rolling back")

    rolled_back = False
    if isinstance(previous, str) and _SHA_RE.match(previous):
        rolled_back = _reset_to(previous, Path(install_dir), run)
    else:
        _log("pending update has no usable previous commit")

    # Either way stop counting, and never take this commit again. Saved
    # before the slow part below: if systemd kills this start for taking too
    # long, the next one must not begin the rollback all over again.
    if rolled_back and overlay_active:
        try:
            Path(runtime_marker).write_text(str(target), encoding="utf-8")
        except OSError as e:
            _log(f"could not write {runtime_marker}: {e}")
    else:
        del state["pending"]
    if isinstance(target, str) and _SHA_RE.match(target):
        state["bad_commit"] = target
    try:
        _save(state_path, state)
    except OSError as e:
        _log(f"could not save state: {e}")

    if rolled_back:
        # Best effort: put the previous commit's dependencies back.
        pip = Path(install_dir) / ".venv" / "bin" / "pip"
        try:
            run([str(pip), "install", "-e", "PythonSrc[rpi]"], cwd=str(install_dir),
                capture_output=True, text=True, timeout=300)
        except Exception as e:
            _log(f"pip reinstall after rollback failed: {e}")

    return "rolled_back" if rolled_back else "rollback_failed"


if __name__ == "__main__":
    try:
        outcome = check_and_rollback()
        if outcome != "none":
            _log(outcome)
    except Exception as e:  # never block the service from starting
        _log(f"error: {e}")
    sys.exit(0)
