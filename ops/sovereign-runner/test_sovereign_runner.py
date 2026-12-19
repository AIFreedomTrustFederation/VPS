#!/usr/bin/env python3
"""Regression tests for the AIFT sovereign worker and release broker.

These tests use real temporary git bare repos, real bundle directories, real
publish commands and a durable SQLite ledger.  They cover the Priority 1
defects: undefined job_id in the isolated path, workspace/artifact containment,
environment allowlisting/credential isolation, unprivileged execution, signed
provenance, replay/concurrency controls, and termination/recovery.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import sys
from pathlib import Path as _Path

sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "tests"))
from ulp002_fake_as import FakeUlpServer

import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
BROKER = HERE / "main-release-broker.py"
WORKER = HERE / "worker.py"
DIGEST = HERE / "cortex-bundle-digest.sh"
WORKER_SECRET = "test-worker-secret-0123456789abcdef"


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


WORKER_MODULE = _load("aift_worker_under_test", WORKER)
BROKER_MODULE = _load("aift_broker_under_test", BROKER)


def _sign_job(job: dict, secret: str = WORKER_SECRET) -> dict:
    payload = {k: v for k, v in job.items() if k != "signature"}
    job["signature"] = "sha256=" + hmac.new(
        secret.encode(), json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()
    return job


def _worker_job(job_id: str, command: str, **overrides) -> dict:
    now = time.time()
    job = {
        "schema": "aift.worker-job.v1",
        "job_id": job_id,
        "nonce": secrets.token_hex(16),
        "lease_id": f"lease-{job_id}",
        "command": command,
        "source": {
            "repository": "AIFreedomTrustFederation/Cortex",
            "commit": "0" * 40,
            "bundle_id": "0" * 40 + "-1-1",
            "bundle_sha256": "1" * 64,
        },
        "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600)),
        "timeout": 30,
        "cpu_quota": "100%",
        "memory_max": "256M",
        "pids_max": 256,
    }
    job.update(overrides)
    return _sign_job(job)


class SovereignTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aift-sovereign-test-"))
        self.workspace_root = self.tmp / "workspaces"
        self.artifact_out = self.tmp / "artifacts"
        self.state_root = self.tmp / "state"
        self.workspace_root.mkdir()
        self.artifact_out.mkdir()
        self.state_root.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _worker_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        if extra:
            env.update(extra)
        return env

    def _worker_command(
        self,
        job: dict,
        receipt: Path,
        extra: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[list[str], Path]:
        job_path = self.tmp / f"job-{job['job_id']}.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        secret_path = self.tmp / f"secret-{job['job_id']}"
        secret_path.write_text(WORKER_SECRET, encoding="utf-8")
        cmd = [
            sys.executable, str(WORKER),
            "--job", str(job_path),
            "--workspace-root", str(self.workspace_root),
            "--artifact-out", str(self.artifact_out),
            "--receipt", str(receipt),
            "--state-root", str(self.state_root),
            "--isolation", "off",
            "--job-secret-file", str(secret_path),
            *(extra or []),
        ]
        return cmd, secret_path

    def _run_worker(
        self,
        job: dict,
        isolation: str = "off",
        extra: list[str] | None = None,
        env: dict[str, str] | None = None,
        receipt: Path | None = None,
    ) -> tuple[subprocess.CompletedProcess, Path]:
        receipt_path = receipt or (self.tmp / f"receipt-{job['job_id']}.json")
        cmd, _ = self._worker_command(job, receipt_path, extra=extra, env=env)
        # The isolation flag is part of the worker invocation; rebuild it here
        # because _worker_command is also used for long-running Popen tests.
        cmd[cmd.index("--isolation") + 1] = isolation
        result = run(cmd, env=self._worker_env(env))
        return result, receipt_path

    def _start_worker(
        self,
        job: dict,
        receipt: Path,
        isolation: str = "off",
        extra: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.Popen:
        cmd, _ = self._worker_command(job, receipt, extra=extra, env=env)
        cmd[cmd.index("--isolation") + 1] = isolation
        return subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=self._worker_env(env),
        )

    def _receipt(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))


class WorkerTests(SovereignTestCase):
    def test_signed_job_runs_with_allowlisted_artifacts_and_no_host_env(self) -> None:
        job = _worker_job(
            "build-1",
            "printf '%s\\n' \"${BUILD_VALUE:-<missing>}\" \"${HOST_SECRET:-<missing>}\" > out.txt",
            env={"BUILD_VALUE": "build-value"},
            artifact_paths=["out.txt"],
        )
        result, receipt_path = self._run_worker(
            job, env={"HOST_SECRET": "host-secret-must-not-inherit"}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["schema"], "aift.worker-receipt.v2")
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertTrue(receipt["signature_verified"])
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["artifacts"][0]["path"], "out.txt")
        self.assertEqual(
            (self.artifact_out / "out.txt").read_text(encoding="utf-8"),
            "build-value\n<missing>\n",
        )
        self.assertNotIn("host-secret-must-not-inherit", receipt_path.read_text(encoding="utf-8"))
        self.assertNotIn("build-value", receipt_path.read_text(encoding="utf-8"))
        log = Path(receipt["log"])
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.workspace_root / "build-1").exists())

    def test_undefined_job_id_in_systemd_execution_path(self) -> None:
        fake_bin = self.tmp / "fakebin"
        fake_bin.mkdir()
        log = self.tmp / "fake-systemd.log"
        (fake_bin / "systemd-run").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "orig=(\"$@\")\n"
            "printf 'ORIG=%s\\n' \"${orig[@]}\" >> " + repr(str(log)) + "\n"
            "unit=''; props=(); envfile=''\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --unit) unit=\"$2\"; shift 2 ;;\n"
            "    --property) props+=(\"$2\"); shift 2 ;;\n"
            "    --) shift; break ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "for ((i=0; i<${#orig[@]}-1; i++)); do\n"
            "  if [[ \"${orig[i]}\" == \"--property\" && \"${orig[i+1]}\" == EnvironmentFile=* ]]; then envfile=\"${orig[i+1]#EnvironmentFile=}\"; fi\n"
            "done\n"
            f"printf 'UNIT=%s\\n' \"$unit\" >> {log}\n"
            f"printf 'ARG=%s\\n' \"$@\" >> {log}\n"
            "for p in \"${props[@]}\"; do printf 'PROP=%s\\n' \"$p\" >> {log}; done\n"
            "if [[ -n \"$envfile\" && -f \"$envfile\" ]]; then set -a; source \"$envfile\"; set +a; fi\n"
            "exec \"$@\"\n",
            encoding="utf-8",
        )
        (fake_bin / "unshare").write_text("#!/usr/bin/env bash\nexec \"$@\"\n", encoding="utf-8")
        for path in (fake_bin / "systemd-run", fake_bin / "unshare"):
            path.chmod(0o755)
        job = _worker_job(
            "job-systemd-1",
            "printf 'systemd-ok\\n' > out.txt",
            artifact_paths=["out.txt"],
        )
        result, receipt_path = self._run_worker(
            job,
            isolation="on",
            extra=["--worker-id", "test-worker"],
            env={"PATH": f"{fake_bin}:{os.environ['PATH']}", "FAKE_SYSTEMD_LOG": str(log)},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log_text = log.read_text(encoding="utf-8")
        self.assertIn("job-systemd-1", log_text)
        self.assertIn("UNIT=aift-worker-job-systemd-1", log_text)
        self.assertIn("ORIG=aift-worker-job-systemd-1", log_text)
        self.assertIn("ORIG=ProtectSystem=strict", log_text)
        self.assertIn("ORIG=EnvironmentFile=", log_text)
        self.assertIn("ARG=printf 'systemd-ok", log_text)
        self.assertIn("ORIG=PrivateNetwork=yes", log_text)
        self.assertIn("ORIG=ReadWritePaths=", log_text)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertEqual(receipt["executor"], "systemd-run")
        self.assertEqual((self.artifact_out / "out.txt").read_text(encoding="utf-8"), "systemd-ok\n")

    def test_workspace_and_artifact_path_containment(self) -> None:
        for job_id, cwd, artifacts in (
            ("escape-cwd", "../escape", ["out.txt"]),
            ("escape-artifact", ".", ["../secret"]),
            ("absolute-artifact", ".", ["/tmp/secret"]),
        ):
            job = _worker_job(job_id, "printf ok > out.txt", cwd=cwd, artifact_paths=artifacts)
            result, receipt_path = self._run_worker(job)
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertIn("escapes the workspace", result.stdout)
            self.assertFalse(receipt_path.exists())
            self.assertFalse((self.workspace_root / job_id).exists())

    def test_artifact_allowlist_required_for_untrusted_builds(self) -> None:
        job = _worker_job("no-allowlist", "printf ok > out.txt")
        result, receipt_path = self._run_worker(job)
        self.assertEqual(result.returncode, 4)
        self.assertIn("artifact_paths is required", result.stdout)
        self.assertFalse(receipt_path.exists())

    def test_all_artifacts_rejects_symlinks(self) -> None:
        job = _worker_job(
            "all-files-link",
            "printf target > target.txt; ln -s target.txt link.txt",
            allow_all_artifacts=True,
        )
        result, receipt_path = self._run_worker(job)
        self.assertEqual(result.returncode, 1, result.stdout)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertNotIn("SUCCEEDED", receipt_path.read_text(encoding="utf-8"))
        self.assertFalse((self.artifact_out / "link.txt").exists())

    def test_symlink_artifact_is_rejected(self) -> None:
        job = _worker_job(
            "build-link",
            "printf 'target\\n' > target.txt; ln -s target.txt link.txt",
            artifact_paths=["link.txt"],
        )
        result, receipt_path = self._run_worker(job)
        self.assertEqual(result.returncode, 1, result.stdout)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertFalse((self.artifact_out / "link.txt").exists())
        self.assertFalse((self.artifact_out / "target.txt").exists())

    def test_environment_allowlist_does_not_inherit_host_secrets(self) -> None:
        job = _worker_job(
            "env-isolation",
            "printf '%s|%s\\n' \"${BUILD_VALUE:-<missing>}\" \"${AWS_SECRET_ACCESS_KEY:-<missing>}\" > out.txt",
            env={"BUILD_VALUE": "explicit"},
            artifact_paths=["out.txt"],
        )
        result, _ = self._run_worker(job, env={"HOST_SECRET": "host", "AWS_SECRET_ACCESS_KEY": "host-aws"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            (self.artifact_out / "out.txt").read_text(encoding="utf-8"),
            "explicit|<missing>\n",
        )

    def test_timeout_terminates_process_group_and_writes_timeout(self) -> None:
        job = _worker_job(
            "build-timeout",
            "sleep 30 & echo $! > child.pid; wait",
            timeout=1,
            artifact_paths=[],
        )
        result, receipt_path = self._run_worker(job)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "TIMEOUT")
        child_pid = int((self.workspace_root / "build-timeout" / "child.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        self.assertTrue((self.workspace_root / "build-timeout").is_dir())
        self.assertTrue(Path(receipt["log"]).is_file())

    def test_sigterm_interrupts_and_terminates_workload(self) -> None:
        job = _worker_job(
            "build-sigterm",
            "sleep 30 & echo $! > child.pid; wait",
            timeout=30,
            artifact_paths=[],
        )
        job_path = self.tmp / "job-sigterm.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        secret_path = self.tmp / "secret-sigterm"
        secret_path.write_text(WORKER_SECRET, encoding="utf-8")
        receipt_path = self.tmp / "receipt-sigterm.json"
        proc = subprocess.Popen(
            [
                sys.executable, str(WORKER),
                "--job", str(job_path),
                "--workspace-root", str(self.workspace_root),
                "--artifact-out", str(self.artifact_out),
                "--receipt", str(receipt_path),
                "--state-root", str(self.state_root),
                "--isolation", "off",
                "--job-secret-file", str(secret_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            if (self.workspace_root / "build-sigterm" / "child.pid").is_file():
                break
            time.sleep(0.05)
        else:
            proc.kill()
            self.fail("worker did not start the workload")
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1, out)
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "INTERRUPTED")
        child_pid = int((self.workspace_root / "build-sigterm" / "child.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_worker_crash_recovery_kills_orphan_and_writes_receipt(self) -> None:
        job = _worker_job(
            "build-crash",
            "sleep 30 & echo $! > child.pid; wait",
            timeout=30,
            artifact_paths=[],
        )
        job_path = self.tmp / "job-crash.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        secret_path = self.tmp / "secret-crash"
        secret_path.write_text(WORKER_SECRET, encoding="utf-8")
        receipt_path = self.tmp / "receipt-crash.json"
        proc = subprocess.Popen(
            [
                sys.executable, str(WORKER),
                "--job", str(job_path),
                "--workspace-root", str(self.workspace_root),
                "--artifact-out", str(self.artifact_out),
                "--receipt", str(receipt_path),
                "--state-root", str(self.state_root),
                "--isolation", "off",
                "--job-secret-file", str(secret_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        row = None
        while time.time() < deadline:
            try:
                conn = sqlite3.connect(self.state_root / "jobs.sqlite3")
                row = conn.execute(
                    "SELECT state,child_pgid FROM jobs WHERE job_id='build-crash'"
                ).fetchone()
                conn.close()
            except sqlite3.Error:
                row = None
            if row and row[0] == "RUNNING" and row[1]:
                break
            time.sleep(0.05)
        else:
            proc.kill()
            self.fail("worker did not register a running job")
        proc.kill()
        proc.wait(timeout=10)
        recover = run([
            sys.executable, str(WORKER),
            "--recover",
            "--workspace-root", str(self.workspace_root),
            "--artifact-out", str(self.artifact_out),
            "--state-root", str(self.state_root),
        ])
        self.assertEqual(recover.returncode, 0, recover.stdout + recover.stderr)
        self.assertTrue(receipt_path.exists())
        receipt = self._receipt(receipt_path)
        self.assertEqual(receipt["event"], "INTERRUPTED")
        self.assertIn("recovered", receipt.get("reason", ""))
        child_pid = int((self.workspace_root / "build-crash" / "child.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        conn = sqlite3.connect(self.state_root / "jobs.sqlite3")
        state = conn.execute("SELECT state FROM jobs WHERE job_id='build-crash'").fetchone()[0]
        conn.close()
        self.assertEqual(state, "INTERRUPTED")

    def test_replay_and_concurrency_are_rejected(self) -> None:
        job = _worker_job(
            "build-replay",
            "sleep 2; printf ok > out.txt",
            artifact_paths=["out.txt"],
        )
        first, receipt_path = self._run_worker(job)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self._receipt(receipt_path)["event"], "SUCCEEDED")
        replay, _ = self._run_worker(job, receipt=receipt_path)
        self.assertEqual(replay.returncode, 4)
        self.assertIn("terminal state", replay.stdout)
        self.assertEqual(self._receipt(receipt_path)["event"], "SUCCEEDED")

        concurrent_job = _worker_job(
            "build-concurrent",
            "sleep 3; printf ok > out.txt",
            artifact_paths=["out.txt"],
        )
        first_receipt = self.tmp / "concurrent-first-receipt.json"
        first_proc = self._start_worker(concurrent_job, first_receipt)
        time.sleep(0.5)
        second_proc, second_receipt = self._run_worker(
            concurrent_job, receipt=self.tmp / "concurrent-receipt.json"
        )
        try:
            first_out, _ = first_proc.communicate(timeout=10)
            self.assertEqual(first_proc.returncode, 0, first_out)
            self.assertEqual(second_proc.returncode, 4, second_proc.stdout)
            self.assertTrue(
                "already running" in second_proc.stdout
                or "workspace already exists" in second_proc.stdout,
                second_proc.stdout,
            )
            self.assertFalse(second_receipt.exists())
            self.assertEqual(self._receipt(first_receipt)["event"], "SUCCEEDED")
        finally:
            if first_proc.poll() is None:
                first_proc.kill()
                first_proc.wait(timeout=10)

    def test_unsigned_and_expired_jobs_are_rejected(self) -> None:
        unsigned = {
            "schema": "aift.worker-job.v1",
            "job_id": "unsigned",
            "nonce": "0123456789abcdef0123456789abcdef",
            "lease_id": "lease-unsigned",
            "command": "printf ok > out.txt",
            "artifact_paths": ["out.txt"],
            "source": {
                "repository": "AIFreedomTrustFederation/Cortex",
                "commit": "0" * 40,
                "bundle_id": "0" * 40 + "-1-1",
                "bundle_sha256": "1" * 64,
            },
            "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600)),
        }
        result, receipt_path = self._run_worker(unsigned)
        self.assertEqual(result.returncode, 4)
        self.assertIn("signature", result.stdout)
        self.assertFalse(receipt_path.exists())

        expired = _worker_job(
            "expired",
            "printf ok > out.txt",
            artifact_paths=["out.txt"],
        )
        expired["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        _sign_job(expired)
        result, receipt_path = self._run_worker(expired)
        self.assertEqual(result.returncode, 4)
        self.assertIn("job expired", result.stdout)
        self.assertFalse(receipt_path.exists())

    def test_worker_refuses_root_without_explicit_opt_in(self) -> None:
        with mock.patch("os.geteuid", return_value=0):
            with self.assertRaises(WORKER_MODULE.WorkerError):
                WORKER_MODULE._check_privileges(False)
            WORKER_MODULE._check_privileges(True)


class BrokerTests(SovereignTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.out = self.tmp / "receipt.json"
        self.marker = self.tmp / "published"
        self.publish_log = self.tmp / "publish.log"
        self.work = self.tmp / "work"
        self.work.mkdir()
        self._git("init", "-q", "-b", "main", self.work)
        (self.work / "hello.txt").write_text("hello\n", encoding="utf-8")
        self._git("add", "hello.txt", cwd=self.work)
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-q", "-m", "initial", cwd=self.work)
        self.bare = self.tmp / "remote.git"
        self._git("init", "-q", "--bare", "-b", "main", self.bare)
        self._git("remote", "add", "origin", str(self.bare), cwd=self.work)
        self._git("push", "-q", "origin", "main", cwd=self.work)
        self.commit = self._git("rev-parse", "HEAD", cwd=self.work).stdout.strip()
        self.bundle = self.store / f"{self.commit}-1-1"
        (self.bundle / "dist").mkdir(parents=True)
        (self.bundle / "dist" / "index.html").write_text("<p>ok</p>\n", encoding="utf-8")
        (self.bundle / "commit.txt").write_text(self.commit + "\n", encoding="utf-8")
        self.digest = run(["bash", str(DIGEST), str(self.bundle)]).stdout.strip()
        self.assertRegex(self.digest, r"^[0-9a-f]{64}$")
        self.publish = f"printf published > {self.marker}"
        self.bad_publish = "exit 7"

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return run(["git", *args], cwd=cwd, check=False)

    def _request(self, **overrides) -> dict:
        now = time.time()
        request = {
            "schema": "aift.main-release-request.v1",
            "request_id": "req-0123456789abcdef",
            "repository": "AIFreedomTrustFederation/c-848263",
            "ref": "refs/heads/main",
            "sha": self.commit,
            "bundle_id": f"{self.commit}-1-1",
            "bundle_sha256": self.digest,
            "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600)),
        }
        request.update(overrides)
        return request

    def _write_request(self, request: dict) -> Path:
        path = self.tmp / f"request-{request['request_id']}.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        return path

    def _run(
        self,
        request_path: Path,
        publish: str | None = None,
        extra: list[str] | None = None,
        publish_env: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        out: Path | None = None,
        sandbox: str = "off",
    ) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable, str(BROKER),
            "--request", str(request_path),
            "--state-db", str(self.tmp / "state.sqlite3"),
            "--store", str(self.store),
            "--digest-script", str(DIGEST),
            "--publish-command", publish or self.publish,
            "--repo-url", str(self.bare),
            "--sandbox", sandbox,
            "--out", str(out or self.out),
            *(extra or []),
        ]
        if publish_env is not None:
            env_path = self.tmp / "publish.env"
            env_path.write_text(json.dumps(publish_env), encoding="utf-8")
            cmd.extend(["--publish-env", str(env_path)])
        return run(cmd, env=self._worker_env(env))

    def _run_webhook(
        self,
        payload: bytes,
        signature: str,
        secret: str,
        extra: list[str] | None = None,
    ) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable, str(BROKER),
            "--state-db", str(self.tmp / "state.sqlite3"),
            "--store", str(self.store),
            "--digest-script", str(DIGEST),
            "--publish-command", self.publish,
            "--repo-url", str(self.bare),
            "--sandbox", "off",
            "--out", str(self.out),
            "--webhook-secret", secret,
            "--signature", signature,
            "--payload", payload.decode(),
            *(extra or []),
        ]
        return run(cmd)

    def _row(self, request_id: str) -> tuple | None:
        conn = sqlite3.connect(self.tmp / "state.sqlite3")
        try:
            return conn.execute(
                "SELECT request_id,state,receipt_path FROM releases WHERE request_id=?",
                (request_id,),
            ).fetchone()
        finally:
            conn.close()

    def test_valid_main_release_publishes_and_receipts(self) -> None:
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["schema"], "aift.main-release-receipt.v2")
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertEqual(receipt["commit"], self.commit)
        self.assertEqual(receipt["main_tip"], self.commit)
        self.assertEqual(receipt["main_tip_after"], self.commit)
        self.assertEqual(receipt["bundle_sha256"], self.digest)
        self.assertTrue(self.marker.is_file())
        self.assertEqual(run(["bash", str(DIGEST), str(self.bundle)]).stdout.strip(), self.digest)
        row = self._row(json.loads(request_path.read_text())["request_id"])
        self.assertEqual(row[1], "SUCCEEDED")
        conn = sqlite3.connect(self.tmp / "state.sqlite3")
        self.assertIsNone(conn.execute("SELECT 1 FROM repo_locks").fetchone())
        conn.close()

    def test_publish_uses_lease_and_releases_it(self) -> None:
        fake = FakeUlpServer().start()
        self.addCleanup(fake.stop)
        token = self.tmp / "token.json"
        token.write_text(json.dumps({
            "client_id": "test-client",
            "refresh_token": "fake-refresh-token",
            "access_token": "",
            "expires_at": 0,
        }), encoding="utf-8")
        os.chmod(token, 0o600)
        request_path = self._write_request(self._request())
        result = self._run(request_path, env={
            "ULP002_BASE_URL": fake.base_url,
            "ULP002_CLIENT_ID": "test-client",
            "ULP002_TOKEN_FILE": str(token),
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertEqual(receipt["lease"]["scope"], "deploy:publish")
        self.assertEqual(receipt["lease"]["revision"], self.commit)
        self.assertEqual(receipt["lease"]["state"], "active")
        self.assertTrue(self.marker.is_file())
        events = [e.get("event") for e in fake.events]
        self.assertIn("begin", events)
        self.assertIn("end", events)
        self.assertEqual(fake.lease["state"], "released")
        self.assertEqual(fake.session["state"], "ended")

    def test_publish_fails_closed_when_lease_is_denied(self) -> None:
        fake = FakeUlpServer(deny_begin=True).start()
        self.addCleanup(fake.stop)
        token = self.tmp / "token.json"
        token.write_text(json.dumps({
            "client_id": "test-client",
            "refresh_token": "fake-refresh-token",
            "access_token": "",
            "expires_at": 0,
        }), encoding="utf-8")
        os.chmod(token, 0o600)
        request_path = self._write_request(self._request())
        result = self._run(request_path, env={
            "ULP002_BASE_URL": fake.base_url,
            "ULP002_CLIENT_ID": "test-client",
            "ULP002_TOKEN_FILE": str(token),
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.out.exists())
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertIsNone(receipt.get("lease"))

    def test_feature_branch_is_rejected_before_publish(self) -> None:
        request_path = self._write_request(self._request(ref="refs/heads/feature"))
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("refs/heads/main", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_stale_commit_is_rejected_with_failed_receipt(self) -> None:
        (self.work / "next.txt").write_text("next\n", encoding="utf-8")
        self._git("add", "next.txt", cwd=self.work)
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-q", "-m", "next", cwd=self.work)
        self._git("push", "-q", "origin", "main", cwd=self.work)
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("not the current main tip", result.stdout)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertFalse(self.marker.exists())
        row = self._row(json.loads(request_path.read_text())["request_id"])
        self.assertEqual(row[1], "FAILED")

    def test_digest_mismatch_is_rejected_with_failed_receipt(self) -> None:
        request_path = self._write_request(self._request(bundle_sha256="0" * 64))
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("bundle digest", result.stdout)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertFalse(self.marker.exists())

    def test_tampered_bundle_is_rejected_with_failed_receipt(self) -> None:
        (self.bundle / "dist" / "index.html").write_text("<p>tampered</p>\n", encoding="utf-8")
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("bundle digest", result.stdout)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertFalse(self.marker.exists())

    def test_bundle_symlink_is_rejected(self) -> None:
        (self.bundle / "escape").symlink_to("/etc/passwd")
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("symlink", result.stdout)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertFalse(self.marker.exists())

    def test_webhook_accepts_valid_signature(self) -> None:
        payload = json.dumps(self._request()).encode()
        signature = "sha256=" + hmac.new(
            b"test-webhook-secret", payload, hashlib.sha256
        ).hexdigest()
        result = self._run_webhook(payload, signature, "test-webhook-secret")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertTrue(self.marker.is_file())

    def test_webhook_rejects_bad_signature(self) -> None:
        payload = json.dumps(self._request()).encode()
        signature = "sha256=" + hmac.new(b"wrong", payload, hashlib.sha256).hexdigest()
        result = self._run_webhook(payload, signature, "test-webhook-secret")
        self.assertEqual(result.returncode, 4)
        self.assertIn("signature mismatch", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_failed_publish_writes_failed_receipt_and_no_success(self) -> None:
        request_path = self._write_request(self._request())
        result = self._run(request_path, publish=self.bad_publish)
        self.assertEqual(result.returncode, 1)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertEqual(receipt["publish_exit"], 7)
        self.assertFalse(self.marker.exists())
        row = self._row(json.loads(request_path.read_text())["request_id"])
        self.assertEqual(row[1], "FAILED")

    def test_failed_publish_rolls_back_when_configured(self) -> None:
        rollback = f"rm -f {self.marker}"
        request_path = self._write_request(self._request())
        result = self._run(
            request_path,
            publish=f"printf published > {self.marker}; exit 7",
            extra=["--rollback-command", rollback],
        )
        self.assertEqual(result.returncode, 1)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "FAILED")
        self.assertEqual(receipt["rollback_result"], "exit=0")
        self.assertFalse(self.marker.exists())

    def test_post_publish_main_movement_rolls_back(self) -> None:
        old_commit = self.commit
        publish = (
            f"tmp=$(mktemp -d); git clone -q {self.bare} \"$tmp\"; "
            f"cd \"$tmp\"; git -c user.name=T -c user.email=t@example.com "
            f"commit --allow-empty -qm moved; git push -q origin main; "
            f"printf published > {self.marker}"
        )
        rollback = (
            f"git --git-dir={self.bare} update-ref refs/heads/main {old_commit}; "
            f"rm -f {self.marker}"
        )
        request_path = self._write_request(self._request())
        result = self._run(
            request_path,
            publish=publish,
            extra=["--rollback-command", rollback],
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        receipt = self._receipt(self.out)
        self.assertEqual(receipt["event"], "ROLLED_BACK")
        self.assertTrue(receipt["post_check_moved"])
        self.assertEqual(receipt["rollback_result"], "exit=0")
        self.assertEqual(
            self._git("ls-remote", self.bare, "refs/heads/main").stdout.split()[0],
            old_commit,
        )
        self.assertFalse(self.marker.exists())
        row = self._row(json.loads(request_path.read_text())["request_id"])
        self.assertEqual(row[1], "ROLLED_BACK")

    def test_duplicate_request_id_is_rejected_without_republish(self) -> None:
        request_path = self._write_request(self._request())
        first = self._run(request_path, publish=f"printf first >> {self.publish_log}")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = self._run(request_path, publish=f"printf second >> {self.publish_log}")
        self.assertEqual(second.returncode, 4)
        self.assertIn("replay", second.stdout)
        self.assertEqual(self.publish_log.read_text(encoding="utf-8"), "first")
        self.assertEqual(self._receipt(self.out)["event"], "SUCCEEDED")

    def test_concurrent_releases_are_serialized(self) -> None:
        (self.work / "second.txt").write_text("second\n", encoding="utf-8")
        self._git("add", "second.txt", cwd=self.work)
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-q", "-m", "second", cwd=self.work)
        second_commit = self._git("rev-parse", "HEAD", cwd=self.work).stdout.strip()
        second_bundle = self.store / f"{second_commit}-2-1"
        second_bundle.mkdir(parents=True)
        (second_bundle / "artifact.txt").write_text("second\n", encoding="utf-8")
        second_digest = run(["bash", str(DIGEST), str(second_bundle)]).stdout.strip()
        slow = f"sleep 2; printf first > {self.marker}"
        first_proc = subprocess.Popen(
            [sys.executable, str(BROKER),
             "--request", str(self._write_request(self._request())),
             "--state-db", str(self.tmp / "state.sqlite3"),
             "--store", str(self.store),
             "--digest-script", str(DIGEST),
             "--publish-command", slow,
             "--repo-url", str(self.bare),
             "--sandbox", "off",
             "--out", str(self.tmp / "first-receipt.json")],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        time.sleep(0.5)
        second = self._run(
            self._write_request(self._request(
                request_id="req-second0000000000000000",
                sha=second_commit,
                bundle_id=f"{second_commit}-2-1",
                bundle_sha256=second_digest,
            )),
            publish=f"printf second > {self.marker}",
            out=self.tmp / "second-receipt.json",
        )
        try:
            first_out, _ = first_proc.communicate(timeout=15)
            self.assertEqual(first_proc.returncode, 0, first_out)
            self.assertEqual(second.returncode, 4, second.stdout)
            self.assertIn("another release is active", second.stdout)
            self.assertFalse((self.tmp / "second-receipt.json").exists())
            self.assertEqual(self.marker.read_text(encoding="utf-8"), "first")
            self.assertEqual(
                json.loads((self.tmp / "first-receipt.json").read_text())["event"],
                "SUCCEEDED",
            )
        finally:
            if first_proc.poll() is None:
                first_proc.kill()
                first_proc.wait(timeout=10)

    def test_retry_requires_explicit_token_and_allows_reliable_retry(self) -> None:
        failed = self._run(
            self._write_request(self._request(request_id="req-failed000000000000")),
            publish=self.bad_publish,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(self._receipt(self.out)["event"], "FAILED")
        no_token_out = self.tmp / "no-token-receipt.json"
        no_token = self._run(self._write_request(self._request(
            request_id="req-notoken000000000000",
        )), out=no_token_out)
        self.assertEqual(no_token.returncode, 4)
        self.assertIn("retry requires", no_token.stdout)
        self.assertFalse(no_token_out.exists())
        retried = self._run(
            self._write_request(self._request(
                request_id="req-retry000000000000",
            )),
            extra=["--retry-of", "req-failed000000000000"],
        )
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(self._receipt(self.out)["event"], "SUCCEEDED")
        self.assertEqual(self._row("req-failed000000000000")[1], "FAILED")
        self.assertEqual(self._row("req-retry000000000000")[1], "SUCCEEDED")

    def test_duplicate_successful_release_is_not_redeployed(self) -> None:
        self.assertEqual(self._run(self._write_request(self._request())).returncode, 0)
        duplicate = self._run(self._write_request(self._request(
            request_id="req-duplicate0000000000",
        )))
        self.assertEqual(duplicate.returncode, 4)
        self.assertIn("already has a successful release", duplicate.stdout)

    def test_publish_environment_allowlist_drops_unknown_and_host_secrets(self) -> None:
        marker = self.tmp / "env-marker"
        publish = (
            f"printf '%s|%s|%s\\n' \"${{HOST_SECRET:-<missing>}}\" "
            f"\"${{CLOUDFLARE_API_TOKEN:-<missing>}}\" "
            f"\"${{AWS_SECRET_ACCESS_KEY:-<missing>}}\" > {marker}"
        )
        request_path = self._write_request(self._request())
        result = self._run(
            request_path,
            publish=publish,
            publish_env={
                "CLOUDFLARE_API_TOKEN": "cf-token",
                "AWS_SECRET_ACCESS_KEY": "publish-aws-should-drop",
            },
            env={"HOST_SECRET": "host-secret-should-drop"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            marker.read_text(encoding="utf-8"),
            "<missing>|cf-token|<missing>\n",
        )

    def test_broker_refuses_root_without_explicit_opt_in(self) -> None:
        with mock.patch("os.geteuid", return_value=0):
            with self.assertRaises(BROKER_MODULE.BrokerError):
                BROKER_MODULE._check_privileges(False)
            BROKER_MODULE._check_privileges(True)

    def test_broker_sandbox_properties_and_env_file(self) -> None:
        fake_bin = self.tmp / "fake-broker-bin"
        fake_bin.mkdir()
        log = self.tmp / "fake-broker-systemd.log"
        (fake_bin / "systemd-run").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "orig=(\"$@\")\n"
            "printf 'ORIG=%s\\n' \"${orig[@]}\" >> " + repr(str(log)) + "\n"
            "unit=''; props=(); envfile=''\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --unit) unit=\"$2\"; shift 2 ;;\n"
            "    --property) props+=(\"$2\"); shift 2 ;;\n"
            "    --) shift; break ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "for ((i=0; i<${#orig[@]}-1; i++)); do\n"
            "  if [[ \"${orig[i]}\" == \"--property\" && \"${orig[i+1]}\" == EnvironmentFile=* ]]; then envfile=\"${orig[i+1]#EnvironmentFile=}\"; fi\n"
            "done\n"
            f"printf 'UNIT=%s\\n' \"$unit\" >> {log}\n"
            f"printf 'ARG=%s\\n' \"$@\" >> {log}\n"
            "for p in \"${props[@]}\"; do printf 'PROP=%s\\n' \"$p\" >> {log}; done\n"
            "if [[ -n \"$envfile\" && -f \"$envfile\" ]]; then set -a; source \"$envfile\"; set +a; fi\n"
            "exec \"$@\"\n",
            encoding="utf-8",
        )
        (fake_bin / "systemd-run").chmod(0o755)
        marker = self.tmp / "sandbox-marker"
        publish = f"printf '%s\\n' \"${{CLOUDFLARE_API_TOKEN:-<missing>}}\" > {marker}"
        request_path = self._write_request(self._request())
        result = self._run(
            request_path,
            publish=publish,
            publish_env={"CLOUDFLARE_API_TOKEN": "sandbox-token"},
            env={"PATH": f"{fake_bin}:{os.environ['PATH']}", "FAKE_SYSTEMD_LOG": str(log)},
            sandbox="on",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log_text = log.read_text(encoding="utf-8")
        self.assertIn("ORIG=aift-broker-", log_text)
        self.assertIn("ORIG=ProtectSystem=strict", log_text)
        self.assertIn("ORIG=EnvironmentFile=", log_text)
        self.assertIn("ARG=printf", log_text)
        self.assertIn("ORIG=ReadWritePaths=", log_text)
        self.assertIn("ORIG=EnvironmentFile=", log_text)
        self.assertIn("ORIG=NoNewPrivileges=yes", log_text)
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "sandbox-token")

    def test_expired_request_is_rejected(self) -> None:
        request = self._request(
            request_id="req-expired000000000000",
            issued_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200)),
            expires_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600)),
        )
        result = self._run(self._write_request(request))
        self.assertEqual(result.returncode, 4)
        self.assertIn("request expired", result.stdout)
        self.assertFalse(self.out.exists())

    def test_broker_recover_marks_stale_attempt_and_releases_lock(self) -> None:
        marker = self.tmp / "recover-marker"
        publish = f"sleep 15; printf published > {marker}"
        broker = subprocess.Popen(
            [sys.executable, str(BROKER),
             "--request", str(self._write_request(self._request(request_id="req-recover0000000000"))),
             "--state-db", str(self.tmp / "state.sqlite3"),
             "--store", str(self.store),
             "--digest-script", str(DIGEST),
             "--publish-command", publish,
             "--repo-url", str(self.bare),
             "--sandbox", "off",
             "--out", str(self.tmp / "recover-receipt.json")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        row = None
        while time.time() < deadline:
            try:
                conn = sqlite3.connect(self.tmp / "state.sqlite3")
                row = conn.execute(
                    "SELECT state,publish_pgid FROM releases WHERE request_id='req-recover0000000000'"
                ).fetchone()
                conn.close()
            except sqlite3.Error:
                row = None
            if row and row[0] == "RUNNING" and row[1]:
                break
            time.sleep(0.05)
        else:
            broker.kill()
            self.fail("broker did not register a running publish")
        broker.kill()
        broker.wait(timeout=10)
        recover = run([
            sys.executable, str(BROKER),
            "--recover",
            "--state-db", str(self.tmp / "state.sqlite3"),
        ])
        self.assertEqual(recover.returncode, 0, recover.stdout + recover.stderr)
        self.assertTrue((self.tmp / "recover-receipt.json").exists())
        receipt = self._receipt(self.tmp / "recover-receipt.json")
        self.assertEqual(receipt["event"], "FAILED")
        self.assertIn("interrupted", receipt.get("error", ""))
        self.assertEqual(self._row("req-recover0000000000")[1], "FAILED")
        conn = sqlite3.connect(self.tmp / "state.sqlite3")
        self.assertIsNone(conn.execute("SELECT 1 FROM repo_locks").fetchone())
        conn.close()
        pgid = int(row[1])
        with self.assertRaises(ProcessLookupError):
            os.killpg(pgid, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)