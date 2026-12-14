import json
import fcntl
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import serve  # noqa: E402
import promote  # noqa: E402

PROMOTE = Path(__file__).resolve().parent / "promote.py"
REPO = "AIFreedomTrustFederation/c-848263"
# Fixtures run as the user that owns them, so the origin can always modify the
# release. These tests exercise swap/rollback mechanics and opt out explicitly;
# the write-boundary gate itself is tested without the opt-out below.
SAME_USER_FIXTURE = "--allow-origin-writable-root"


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_bundle(root: Path, commit: str, marker: dict | None = None) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(f"<!doctype html><div id='root'>{commit[:6]}</div>")
    (root / "app.js").write_text("console.log(1);\n")
    (root / "release-marker.json").write_text(json.dumps(
        marker or {"commit": commit, "repository": REPO}
    ))
    return root, serve.root_digest(root)


def start_origin(root: Path, port: int, commit: str, digest: str, app: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parent / "serve.py"),
         "--root", str(root), "--port", str(port), "--bind", "127.0.0.1",
         "--expected-commit", commit, "--expected-digest", digest, "--app", app],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def wait_health(port: int, commit: str, timeout=8) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            import urllib.request

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as r:
                data = json.loads(r.read())
                if data.get("commit") == commit:
                    return
        except Exception:
            time.sleep(0.05)
    raise AssertionError(f"not healthy on {port}: {commit}")


class PromoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile_dir()
        self.runtime = Path(self.tmp) / "runtime"
        self.app = "cortex-test"
        self.port_a = free_port()
        self.port_b = free_port()
        self.port_c = free_port()
        self.commit_a = "a" * 40
        self.commit_b = "b" * 40
        self.commit_c = "c" * 40
        self.bundle_a, self.digest_a = make_bundle(Path(self.tmp) / "a", self.commit_a)
        self.bundle_b, self.digest_b = make_bundle(Path(self.tmp) / "b", self.commit_b)
        self.bundle_c, self.digest_c = make_bundle(Path(self.tmp) / "c", self.commit_c)
        # Corrupt C after computing its digest so its digest no longer matches contents.
        (self.bundle_c / "index.html").write_text("tampered\n")
        self.proc_a = start_origin(self.bundle_a, self.port_a, self.commit_a, self.digest_a, self.app)
        self.addCleanup(self.cleanup_origins)
        state = {
            "app": self.app, "port": self.port_a, "commit": self.commit_a,
            "digest": self.digest_a, "bundle": str(self.bundle_a), "pid": self.proc_a.pid,
            "process_identity": promote.process_identity(self.proc_a.pid),
        }
        state_path = self.runtime / "apps" / self.app / "active.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state))
        wait_health(self.port_a, self.commit_a)

    def cleanup_origins(self):
        # Only signal fixture origins whose /proc command line binds this test's private root.
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
                if str(self.tmp).encode() + b"/" in b" ".join(argv) and b"--root" in argv and any(
                        part.endswith(b"/serve.py") for part in argv):
                    os.kill(int(entry.name), signal.SIGTERM)
            except (OSError, ValueError):
                pass
        try:
            self.proc_a.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc_a.kill()
            self.proc_a.wait(timeout=5)
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_promote_swaps_and_drains_old(self):
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.3", SAME_USER_FIXTURE],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GREEN", result.stdout)
        state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
        self.assertEqual(state["port"], self.port_b)
        self.assertEqual(state["commit"], self.commit_b)
        self.assertEqual(state["previous_commit"], self.commit_a)
        self.assertEqual(state["previous_digest"], self.digest_a)
        wait_health(self.port_b, self.commit_b)
        # Old origin is drained after the swap, but the new one serves.
        self.proc_a.wait(timeout=5)
        self.assertIsNotNone(self.proc_a.returncode)
        receipt = (self.runtime / "receipts" / f"{self.app}.jsonl").read_text()
        self.assertIn(self.commit_b, receipt)

    def test_failed_candidate_does_not_replace_healthy(self):
        # Digest mismatch: promotion must refuse before touching active.json.
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_c, "--expected-commit", self.commit_c,
             "--expected-digest", self.digest_c, "--candidate-port", str(self.port_c)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("promote_refused", result.stdout)
        state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
        self.assertEqual(state["commit"], self.commit_a)
        self.assertEqual(state["port"], self.port_a)
        wait_health(self.port_a, self.commit_a)

    def test_rollback_restores_previous(self):
        subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.3", SAME_USER_FIXTURE],
            check=True, capture_output=True, text=True,
        )
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--rollback", "--candidate-port", str(self.port_c), SAME_USER_FIXTURE],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ROLLED_BACK", result.stdout)
        state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
        self.assertEqual(state["commit"], self.commit_a)
        wait_health(self.port_c, self.commit_a)


    def test_rollback_rejects_tampered_previous_release(self):
        subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.1", SAME_USER_FIXTURE], check=True, capture_output=True, text=True)
        state_path = self.runtime / "apps" / self.app / "active.json"
        before = state_path.read_bytes()
        (self.bundle_a / "index.html").write_text("tampered previous bundle")
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--rollback", "--candidate-port", str(self.port_c), SAME_USER_FIXTURE],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(state_path.read_bytes(), before)
        wait_health(self.port_b, self.commit_b)

    def test_promotion_requires_digest_and_distinct_port(self):
        common = [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
                  "--bundle", self.bundle_b, "--expected-commit", self.commit_b]
        state_path = self.runtime / "apps" / self.app / "active.json"
        before = state_path.read_bytes()
        missing = subprocess.run(common, capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2, missing.stdout)
        same = subprocess.run(common + ["--expected-digest", self.digest_b,
                              "--candidate-port", str(self.port_a)], capture_output=True, text=True)
        self.assertEqual(same.returncode, 3, same.stdout)
        self.assertEqual(state_path.read_bytes(), before)

    def test_rollback_requires_recorded_previous_digest(self):
        path = self.runtime / "apps" / self.app / "active.json"
        state = json.loads(path.read_text())
        state.update(previous_bundle=str(self.bundle_b), previous_commit=self.commit_b)
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--rollback", "--candidate-port", str(self.port_c)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertEqual(path.read_bytes(), before)


    def test_promotion_and_rollback_share_exclusive_lock(self):
        state = self.runtime / "apps" / self.app / "active.json"
        before = state.read_bytes()
        base = [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app]
        with (state.parent / ".promotion.lock").open("w") as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            for command in (base + ["--rollback"], base + ["--bundle", self.bundle_b,
                            "--expected-commit", self.commit_b, "--expected-digest", self.digest_b]):
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertEqual(state.read_bytes(), before)
        self.assertIsNone(self.proc_a.poll())

    def test_stale_process_identity_never_signals_unrelated_process(self):
        with subprocess.Popen(["/bin/sleep", "10"]) as unrelated:
            try:
                state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
                state["pid"] = unrelated.pid
                self.assertFalse(promote.drain_origin(state, 0))
                self.assertIsNone(unrelated.poll())
                state["process_identity"] = promote.process_identity(unrelated.pid)
                self.assertFalse(promote.drain_origin(state, 0))
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.terminate()

    def test_promotion_refuses_origin_that_can_modify_its_release(self):
        state_path = self.runtime / "apps" / self.app / "active.json"
        before = state_path.read_bytes()
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        refusal = [json.loads(line) for line in result.stdout.splitlines()
                   if '"promote_refused"' in line][-1]
        self.assertEqual(refusal["reason"], "origin_can_modify_release")
        self.assertTrue(refusal["write_boundary"]["origin_can_modify"])
        self.assertEqual(state_path.read_bytes(), before)
        self.assertIsNone(self.proc_a.poll())
        with self.assertRaises(OSError):
            import socket
            socket.create_connection(("127.0.0.1", self.port_b), timeout=0.5).close()

    def test_rollback_refuses_origin_that_can_modify_its_release(self):
        subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.1", SAME_USER_FIXTURE], check=True, capture_output=True, text=True)
        state_path = self.runtime / "apps" / self.app / "active.json"
        before = state_path.read_bytes()
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--rollback", "--candidate-port", str(self.port_c)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("origin_can_modify_release", result.stdout)
        self.assertEqual(state_path.read_bytes(), before)
        wait_health(self.port_b, self.commit_b)

    def test_ready_gate_requires_verified_snapshot_integrity(self):
        payload = {"ready": True, "commit": self.commit_a, "digest": self.digest_a,
                   "integrity": {"state": "verified", "served_from": "verified-memory-snapshot",
                                 "disk_digest": self.digest_a},
                   "write_boundary": {"origin_can_modify": False}}
        self.assertIsNone(promote.boundary_refusal(payload, False))
        self.assertEqual(promote.boundary_refusal({}, True), "write_boundary_unreported")
        payload["write_boundary"]["origin_can_modify"] = True
        self.assertEqual(promote.boundary_refusal(payload, False), "origin_can_modify_release")
        self.assertIsNone(promote.boundary_refusal(payload, True))

    def test_cli_requires_explicit_mode_and_rejects_production_fixture_optout(self):
        common = [sys.executable, str(PROMOTE), "--runtime", self.runtime, "--app", self.app,
                  "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
                  "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b)]
        path = self.runtime / "apps" / self.app / "active.json"
        before = path.read_bytes()
        self.assertEqual(subprocess.run(common, capture_output=True).returncode, 2)
        result = subprocess.run(common + ["--production", SAME_USER_FIXTURE], capture_output=True, text=True)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(self.proc_a.poll())

    def test_transition_gate_failure_stops_candidate_before_active_switch(self):
        from types import SimpleNamespace
        path = self.runtime / "apps" / self.app / "active.json"
        before = path.read_bytes()
        candidate = start_origin(self.bundle_b, self.port_b, self.commit_b, self.digest_b, self.app)
        self.addCleanup(lambda: promote.stop_process(candidate, 2))
        wait_health(self.port_b, self.commit_b)
        admission = mock.Mock()
        admission.reserve.side_effect = ValueError("expired independent authorization")
        with self.assertRaisesRegex(ValueError, "expired"):
            promote.transition_evidence(SimpleNamespace(admission=admission), {}, {}, candidate)
        self.assertIsNotNone(candidate.poll())
        self.assertEqual(path.read_bytes(), before)

    def test_corrupt_active_state_fails_closed(self):
        state = self.runtime / "apps" / self.app / "active.json"
        state.write_text("invalid json")
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--fixture-mode", "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b], capture_output=True, text=True)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(state.read_text(), "invalid json")
        self.assertIsNone(self.proc_a.poll())


    def test_pre_replace_sync_failure_stops_candidate_and_preserves_active(self):
        path = self.runtime / "apps" / self.app / "active.json"
        before = path.read_bytes()
        candidate = start_origin(self.bundle_b, self.port_b, self.commit_b, self.digest_b, self.app)
        self.addCleanup(lambda: promote.stop_process(candidate, 2))
        wait_health(self.port_b, self.commit_b)
        with mock.patch.object(promote.os, "fsync", side_effect=OSError("fixture file sync failure")):
            self.assertFalse(promote.commit_candidate(path, {"commit": self.commit_b}, candidate))
        self.assertIsNotNone(candidate.poll())
        self.assertEqual(path.read_bytes(), before)
        wait_health(self.port_a, self.commit_a)

    def test_post_replace_sync_failure_keeps_both_origins_for_recovery(self):
        path = self.runtime / "apps" / self.app / "active.json"
        candidate = start_origin(self.bundle_b, self.port_b, self.commit_b, self.digest_b, self.app)
        self.addCleanup(lambda: promote.stop_process(candidate, 2))
        wait_health(self.port_b, self.commit_b)
        new_state = {"commit": self.commit_b, "port": self.port_b, "pid": candidate.pid}
        real_sync = os.fsync
        calls = []
        def sync(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError("fixture directory sync failure")
            return real_sync(fd)
        with mock.patch.object(promote.os, "fsync", side_effect=sync):
            self.assertFalse(promote.commit_candidate(path, new_state, candidate))
        self.assertEqual(json.loads(path.read_text()), new_state)
        self.assertIsNone(candidate.poll())
        self.assertIsNone(self.proc_a.poll())
        wait_health(self.port_a, self.commit_a)
        wait_health(self.port_b, self.commit_b)


    def test_uncertain_production_transition_blocks_other_commit(self):
        path = self.runtime / "apps" / self.app / "active.json"
        candidate = start_origin(self.bundle_b, self.port_b, self.commit_b, self.digest_b, self.app)
        self.addCleanup(lambda: promote.stop_process(candidate, 2))
        wait_health(self.port_b, self.commit_b)
        new_state = {"commit": self.commit_b, "port": self.port_b, "pid": candidate.pid,
                     "fixture_only": False, "transition_id": "a"*64}
        def uncertain(path, state):
            path.write_text(json.dumps(state))
            raise promote.StateCommitUncertain("fixture post-replace sync failure")
        with mock.patch.object(promote, "write_state_atomic", side_effect=uncertain):
            self.assertFalse(promote.commit_candidate(path, new_state, candidate))
        self.assertIsNone(candidate.poll())
        self.assertIsNone(self.proc_a.poll())
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            promote.require_no_pending(path)
        pending = json.loads(promote.pending_path(path).read_text())
        self.assertEqual(pending["transition_id"], new_state["transition_id"])

    def test_unconfirmed_drain_records_receipt_and_retains_hold(self):
        path = self.runtime / "apps" / self.app / "active.json"
        new_state = {"commit": self.commit_b, "fixture_only": False, "transition_id": "b"*64}
        promote.begin_transition(path, new_state)
        self.assertFalse(promote.finish_transition(path, new_state, False))
        self.assertTrue(promote.pending_path(path).exists())
        receipt = path.parent / "transitions" / ("b"*64 + ".json")
        self.assertEqual(json.loads(receipt.read_text())["outcome"], "ACTIVE_DRAIN_UNCONFIRMED")
        before = receipt.read_bytes()
        self.assertFalse(promote.finish_transition(path, new_state, True))
        self.assertEqual(receipt.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            promote.require_no_pending(path)


def tempfile_dir() -> str:
    import tempfile

    return tempfile.mkdtemp(dir="/tmp")


if __name__ == "__main__":
    unittest.main(verbosity=2)