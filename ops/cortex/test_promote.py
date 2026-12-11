import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import serve  # noqa: E402

PROMOTE = Path(__file__).resolve().parent / "promote.py"
REPO = "AIFreedomTrustFederation/c-848263"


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
        self.addCleanup(lambda: self.proc_a.poll() is not None or self.proc_a.kill())
        state = {
            "app": self.app, "port": self.port_a, "commit": self.commit_a,
            "digest": self.digest_a, "bundle": str(self.bundle_a), "pid": self.proc_a.pid,
        }
        state_path = self.runtime / "apps" / self.app / "active.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state))
        wait_health(self.port_a, self.commit_a)

    def test_promote_swaps_and_drains_old(self):
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.3"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GREEN", result.stdout)
        state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
        self.assertEqual(state["port"], self.port_b)
        self.assertEqual(state["commit"], self.commit_b)
        self.assertEqual(state["previous_commit"], self.commit_a)
        wait_health(self.port_b, self.commit_b)
        # Old origin is drained after the swap, but the new one serves.
        self.proc_a.wait(timeout=5)
        self.assertIsNotNone(self.proc_a.returncode)
        receipt = (self.runtime / "receipts" / f"{self.app}.jsonl").read_text()
        self.assertIn(self.commit_b, receipt)

    def test_failed_candidate_does_not_replace_healthy(self):
        # Digest mismatch: promotion must refuse before touching active.json.
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--runtime", self.runtime, "--app", self.app,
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
            [sys.executable, str(PROMOTE), "--runtime", self.runtime, "--app", self.app,
             "--bundle", self.bundle_b, "--expected-commit", self.commit_b,
             "--expected-digest", self.digest_b, "--candidate-port", str(self.port_b),
             "--drain-grace", "0.3"],
            check=True, capture_output=True, text=True,
        )
        result = subprocess.run(
            [sys.executable, str(PROMOTE), "--runtime", self.runtime, "--app", self.app,
             "--rollback", "--candidate-port", str(self.port_c)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ROLLED_BACK", result.stdout)
        state = json.loads((self.runtime / "apps" / self.app / "active.json").read_text())
        self.assertEqual(state["commit"], self.commit_a)
        wait_health(self.port_c, self.commit_a)


def tempfile_dir() -> str:
    import tempfile

    return tempfile.mkdtemp()


if __name__ == "__main__":
    unittest.main(verbosity=2)