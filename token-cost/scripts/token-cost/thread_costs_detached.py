#!/usr/bin/env python3
"""Run the Thread cost snapshot beyond the synchronous trigger's 300-second limit.

The snapshot is incremental and takes seconds, but a rebuild (no state, or the
query, cuts or timezone changed) reads every ContextCaptured row and takes
minutes. Run synchronously, a rebuild would time out on every fire and never
save its state. Same pattern as apps/token-cost/scripts/run_detached.py."""
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

TIMEOUT_S = 1800
# The lucidos CLI's message when the engine refuses connections (stopped or restarting).
ENGINE_DOWN = "Is the engine running?"


def run_snapshot(workspace: Path, state: Path, lock_fd: int, timeout: float) -> None:
    """The inherited descriptor holds the lock until this worker exits."""
    with os.fdopen(lock_fd, "a"), (state / "last-run.log").open("w") as log:
        started = time.monotonic()
        script = workspace / "data" / "scripts" / "token-cost" / "thread_costs.py"
        try:
            with subprocess.Popen(
                [sys.executable, str(script)], stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as rollup:
                try:
                    rc = rollup.wait(timeout=timeout)
                    why = f"exit {rc}" if rc else None
                except subprocess.TimeoutExpired:
                    # Stop any psql or CLI subprocess before releasing the lock.
                    try:
                        os.killpg(rollup.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    rc, why = -1, f"timed out after {timeout:g}s"
        except OSError as error:
            rc, why = -1, f"could not start snapshot: {error}"
        pending = state / "last-run.tmp"
        pending.write_text(json.dumps({"rc": rc, "why": why, "seconds": round(time.monotonic() - started)}))
        pending.replace(state / "last-run.json")


def report_previous(state: Path) -> bool:
    try:
        status = json.loads((state / "last-run.json").read_text())
    except FileNotFoundError:
        return False
    except ValueError:
        print("previous detached snapshot status is unreadable", file=sys.stderr)
        return True
    try:
        with (state / "last-run.log").open("rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 1500))
            tail = log.read().decode(errors="replace").strip()
    except FileNotFoundError:
        tail = ""
    if status["rc"] and ENGINE_DOWN in tail:
        # The engine was stopped or restarting; the next run catches up from the last seq.
        print(f"previous snapshot skipped: engine unreachable ({status['seconds']}s)")
        return False
    if status["rc"]:
        print(f"previous detached snapshot failed ({status['why']}, "
              f"{status['seconds']}s). Log tail:\n{tail}", file=sys.stderr)
        return True
    if tail:
        print(f"previous run ({status['seconds']}s): {tail.splitlines()[-1]}")
    return False


def launch(workspace: Path, state: Path) -> int:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "snapshot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("previous snapshot still running, skipped this fire")
            return 0

        failed = report_previous(state)

        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(lock.fileno()), str(TIMEOUT_S)],
            cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock.fileno(),),
        )
        print(f"snapshot started in the background (up to {TIMEOUT_S}s)")
        return int(failed)


def main() -> int:
    workspace_path = os.environ.get("LUCIDOS_WORKSPACE")
    if not workspace_path:
        sys.exit("LUCIDOS_WORKSPACE is required")
    workspace = Path(workspace_path).resolve()
    state = workspace / ".lucidos" / "tmp" / "thread-cost-snapshot" / "runner"
    if sys.argv[1:2] == ["--worker"]:
        run_snapshot(workspace, state, int(sys.argv[2]), float(sys.argv[3]))
        return 0
    return launch(workspace, state)


if __name__ == "__main__":
    sys.exit(main())
