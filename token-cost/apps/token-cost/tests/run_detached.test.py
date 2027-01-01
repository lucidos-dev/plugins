"""Exercise the detached launcher against a fake rollup in a temp workspace."""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_detached.py"
SNAPSHOT_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "token-cost" / "thread_costs_detached.py"


class DetachedRollup(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory(prefix="rollup test "))
        self.workspace = Path(workspace)
        self.state = self.workspace / ".lucidos" / "tmp" / "token-cost-rollup"
        self.status = self.state / "last-run.json"
        self.rollup = self.workspace / "data" / "apps" / "token-cost" / "scripts" / "rollup.py"
        self.rollup.parent.mkdir(parents=True)
        self.env = dict(os.environ, LUCIDOS_WORKSPACE=workspace, ROLLUP_TEST_MARKER="inherited")

    def launch(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT)], cwd=self.workspace.parent, env=self.env,
            capture_output=True, text=True, timeout=5,
        )

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("detached worker did not reach the expected state")

    def worker_finished(self):
        if not self.status.exists():
            return False
        with (self.state / "rollup.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def test_requires_workspace(self):
        self.env.pop("LUCIDOS_WORKSPACE")
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LUCIDOS_WORKSPACE is required", result.stderr)

    def test_returns_while_worker_is_live_and_skips_overlap(self):
        self.rollup.write_text("""
import os
import time
from pathlib import Path

Path('started').write_text(os.environ['ROLLUP_TEST_MARKER'])
while not Path('finish').exists():
    time.sleep(0.02)
print('rollup summary')
""")
        started = self.workspace / "started"
        finish = self.workspace / "finish"
        try:
            first = self.launch()
            self.assertEqual(first.returncode, 0, first.stderr)
            self.wait_for(started.exists)
            self.assertEqual(started.read_text(), "inherited")
            self.assertIn("still running, skipped", self.launch().stdout)
            self.assertFalse(self.status.exists())
        finally:
            finish.touch()
            self.wait_for(self.worker_finished)
        self.assertEqual(json.loads(self.status.read_text())["rc"], 0)
        self.assertEqual((self.state / "last-run.log").read_text().strip(), "rollup summary")

    def test_reports_failed_run_and_retries(self):
        self.rollup.write_text("import sys\nsys.exit('rollup failed')\n")
        self.assertEqual(self.launch().returncode, 0)
        self.wait_for(self.worker_finished)
        self.rollup.write_text("print('retry finished')\n")
        retry = self.launch()
        self.assertEqual(retry.returncode, 1)
        self.assertIn("previous detached rollup failed (exit 1", retry.stderr)
        self.assertIn("rollup failed", retry.stderr)
        self.wait_for(lambda: self.worker_finished() and json.loads(self.status.read_text())["rc"] == 0)

    def test_watchdog_terminates_rollup_and_records_timeout(self):
        self.rollup.write_text("import time\ntime.sleep(30)\n")
        self.state.mkdir(parents=True)
        with (self.state / "rollup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            worker = subprocess.run(
                [sys.executable, str(SCRIPT), "--worker", str(lock.fileno()), "0.2"],
                cwd=self.workspace, env=self.env, pass_fds=(lock.fileno(),), timeout=5,
            )
        self.assertEqual(worker.returncode, 0)
        status = json.loads(self.status.read_text())
        self.assertEqual(status["rc"], -1)
        self.assertEqual(status["why"], "timed out after 0.2s")


    def test_treats_unreachable_engine_as_skipped(self):
        self.rollup.write_text("import sys\nsys.exit('Error: connection refused. Is the engine running?')\n")
        self.assertEqual(self.launch().returncode, 0)
        self.wait_for(self.worker_finished)
        self.rollup.write_text("print('recovered')\n")
        retry = self.launch()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn("previous rollup skipped: engine unreachable", retry.stdout)
        self.assertEqual(retry.stderr, "")
        self.wait_for(lambda: self.worker_finished() and json.loads(self.status.read_text())["rc"] == 0)

    def test_snapshot_treats_unreachable_engine_as_skipped(self):
        state = self.workspace / ".lucidos" / "tmp" / "thread-cost-snapshot" / "runner"
        status = state / "last-run.json"
        snap = self.workspace / "data" / "scripts" / "token-cost" / "thread_costs.py"
        snap.parent.mkdir(parents=True)

        def launch_snap():
            return subprocess.run(
                [sys.executable, str(SNAPSHOT_SCRIPT)], cwd=self.workspace.parent, env=self.env,
                capture_output=True, text=True, timeout=5,
            )

        def snap_finished():
            if not status.exists():
                return False
            with (state / "snapshot.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
            return True

        snap.write_text("import sys\nsys.exit('Error: connection refused. Is the engine running?')\n")
        self.assertEqual(launch_snap().returncode, 0)
        self.wait_for(snap_finished)
        snap.write_text("print('recovered')\n")
        retry = launch_snap()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn("previous snapshot skipped: engine unreachable", retry.stdout)
        self.assertEqual(retry.stderr, "")
        self.wait_for(lambda: snap_finished() and json.loads(status.read_text())["rc"] == 0)


if __name__ == "__main__":
    unittest.main()
