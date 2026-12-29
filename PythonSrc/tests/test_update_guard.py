import json

import pytest

import update_guard

PREV = "a" * 40
TARGET = "b" * 40


class Runner:
    """Records commands; every command succeeds unless told otherwise."""

    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = fail_on

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))

        class Result:
            returncode = 1 if any(word in cmd for word in self.fail_on) else 0
            stdout = ""
            stderr = ""
        return Result()


@pytest.fixture
def state_path(temp_dir):
    return temp_dir / "update_state.json"


def write_pending(path, starts=0, **extra):
    pending = {"previous": PREV, "target": TARGET, "starts": starts}
    pending.update(extra)
    path.write_text(json.dumps({"pending": pending, "last_code_check": "2026-12-28"}))


def run_guard(state_path, temp_dir, runner, invocation="inv-1"):
    return update_guard.check_and_rollback(
        state_path=state_path, install_dir=temp_dir, run=runner, invocation_id=invocation)


class TestNoPendingUpdate:
    def test_missing_state_file_does_nothing(self, state_path, temp_dir):
        runner = Runner()
        assert run_guard(state_path, temp_dir, runner) == "none"
        assert runner.calls == []

    def test_corrupt_state_file_does_nothing(self, state_path, temp_dir):
        state_path.write_text("{not json")
        runner = Runner()
        assert run_guard(state_path, temp_dir, runner) == "none"
        assert runner.calls == []


class TestCountingStarts:
    def test_each_start_is_counted(self, state_path, temp_dir):
        write_pending(state_path)
        runner = Runner()
        assert run_guard(state_path, temp_dir, runner, "inv-1") == "counting"
        assert run_guard(state_path, temp_dir, runner, "inv-2") == "counting"
        assert json.loads(state_path.read_text())["pending"]["starts"] == 2
        assert runner.calls == []

    def test_same_service_start_is_counted_once(self, state_path, temp_dir):
        # ExecStartPre and main.py both call the guard for one start.
        write_pending(state_path)
        runner = Runner()
        run_guard(state_path, temp_dir, runner, "inv-1")
        run_guard(state_path, temp_dir, runner, "inv-1")
        assert json.loads(state_path.read_text())["pending"]["starts"] == 1


class TestRollback:
    def test_rolls_back_after_too_many_unhealthy_starts(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        runner = Runner()
        assert run_guard(state_path, temp_dir, runner) == "rolled_back"
        assert ["git", "reset", "--keep", PREV] in runner.calls
        state = json.loads(state_path.read_text())
        assert "pending" not in state
        assert state["bad_commit"] == TARGET
        assert state["last_code_check"] == "2026-12-28"  # unrelated keys survive

    def test_falls_back_to_hard_reset(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        runner = Runner(fail_on=("--keep",))
        assert run_guard(state_path, temp_dir, runner) == "rolled_back"
        assert ["git", "reset", "--hard", PREV] in runner.calls

    def test_failed_rollback_stops_counting_but_remembers_bad_commit(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        runner = Runner(fail_on=("reset",))
        assert run_guard(state_path, temp_dir, runner) == "rollback_failed"
        state = json.loads(state_path.read_text())
        assert "pending" not in state
        assert state["bad_commit"] == TARGET

    def test_refuses_a_previous_commit_that_is_not_a_sha(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS, previous="--upload-pack=evil")
        runner = Runner()
        assert run_guard(state_path, temp_dir, runner) == "rollback_failed"
        assert runner.calls == []


class TestInterruptedRollback:
    def test_outcome_is_recorded_before_the_slow_reinstall(self, state_path, temp_dir):
        # systemd kills a start that takes too long. If that happens during
        # pip, the next start must not find the update still pending and
        # begin the rollback (and the pip run) all over again, forever.
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        seen = {}

        class KilledDuringPip(Runner):
            def __call__(self, cmd, **kwargs):
                if "install" in cmd:
                    seen["state"] = json.loads(state_path.read_text())
                    raise KeyboardInterrupt  # stands in for SIGKILL
                return super().__call__(cmd, **kwargs)

        with pytest.raises(KeyboardInterrupt):
            run_guard(state_path, temp_dir, KilledDuringPip())
        assert "pending" not in seen["state"]
        assert seen["state"]["bad_commit"] == TARGET

        runner = Runner()
        assert run_guard(state_path, temp_dir, runner, invocation="inv-2") == "none"
        assert runner.calls == []


class TestUnit:
    def test_unit_gives_the_guard_time_to_finish(self):
        # ExecStartPre is bounded by TimeoutStartSec (90 s by default), less
        # than pip can need on a Pi Zero.
        from pathlib import Path
        unit = (Path(update_guard.__file__).parent / "goalstick.service").read_text()
        assert "ExecStartPre=-/usr/bin/python3 __INSTALL_DIR__/PythonSrc/update_guard.py" in unit
        timeout = [line for line in unit.splitlines() if line.startswith("TimeoutStartSec=")]
        assert timeout and int(timeout[0].split("=")[1]) >= 600


class TestRollbackUnderReadOnlyOverlay:
    """With the overlay active the checkout is reset in RAM only; the SD card keeps the bad commit."""

    def guard(self, state_path, temp_dir, runner, invocation="inv-1"):
        return update_guard.check_and_rollback(
            state_path=state_path, install_dir=temp_dir, run=runner, invocation_id=invocation,
            overlay_active=True, runtime_marker=temp_dir / "rolled-back")

    def test_record_is_kept_so_the_next_boot_rolls_back_again(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        runner = Runner()
        assert self.guard(state_path, temp_dir, runner) == "rolled_back"
        assert ["git", "reset", "--keep", PREV] in runner.calls
        state = json.loads(state_path.read_text())
        assert state["pending"]["target"] == TARGET
        assert state["bad_commit"] == TARGET

    def test_later_starts_in_the_same_boot_do_not_roll_back_again(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        self.guard(state_path, temp_dir, Runner())
        runner = Runner()
        assert self.guard(state_path, temp_dir, runner, invocation="inv-2") == "none"
        assert runner.calls == []

    def test_after_a_reboot_the_rollback_is_repeated_at_once(self, state_path, temp_dir):
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        self.guard(state_path, temp_dir, Runner())
        (temp_dir / "rolled-back").unlink()   # /run is emptied by the reboot
        runner = Runner()
        assert self.guard(state_path, temp_dir, runner, invocation="inv-9") == "rolled_back"
        assert ["git", "reset", "--keep", PREV] in runner.calls

    def test_read_write_boot_finishes_the_job_on_disk(self, state_path, temp_dir):
        # The next update boots read-write: now the reset reaches the SD card.
        write_pending(state_path, starts=update_guard.MAX_START_ATTEMPTS)
        self.guard(state_path, temp_dir, Runner())
        outcome = update_guard.check_and_rollback(
            state_path=state_path, install_dir=temp_dir, run=Runner(), invocation_id="inv-rw",
            overlay_active=False, runtime_marker=temp_dir / "absent")
        assert outcome == "rolled_back"
        assert "pending" not in json.loads(state_path.read_text())
