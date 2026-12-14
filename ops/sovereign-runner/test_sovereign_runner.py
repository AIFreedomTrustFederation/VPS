#!/usr/bin/env python3
"""Tests for the trusted main-only release broker and ephemeral worker.

These are local, deterministic tests: a real temporary git bare repo, real
bundle directories and a real publish command.  They exercise rejection paths
and the success path; they do not replace production commissioning or browser
acceptance.
"""
from __future__ import annotations

import hashlib
import base64
import importlib.util
import hmac
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import fcntl
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
BROKER = HERE / "main-release-broker.py"
WORKER = HERE / "worker.py"
DIGEST = HERE / "cortex-bundle-digest.sh"


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


class BrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aift-broker-test-"))
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.out = self.tmp / "receipt.json"
        self.marker = self.tmp / "published"
        self.bad_marker = self.tmp / "bad-published"
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.key = b"synthetic-verifier-key-for-tests-only"
        self.key_file = self.tmp / "verifier.key"
        self.key_file.write_bytes(self.key)
        self.key_file.chmod(0o600)
        self.webhook_key = "synthetic-webhook-key-for-tests-only"
        self.webhook_file = self.tmp / "webhook.key"
        self.webhook_file.write_text(self.webhook_key)
        self.webhook_file.chmod(0o600)

        # A real bare repository with a main branch and one commit.
        self.work = self.tmp / "work"
        self.work.mkdir()
        self._git("init", "-q", "-b", "main", self.work)
        (self.work / "hello.txt").write_text("hello\n", encoding="utf-8")
        self._git("add", "hello.txt", cwd=self.work)
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-q", "-m", "initial", cwd=self.work)
        self.bare = self.tmp / "remote.git"
        self._git("init", "-q", "--bare", self.bare)
        self._git("remote", "add", "origin", str(self.bare), cwd=self.work)
        self._git("push", "-q", "origin", "main", cwd=self.work)
        self.commit = self._git("rev-parse", "HEAD", cwd=self.work).stdout.strip()

        # A bundle with one regular file.
        self.bundle = self.store / f"{self.commit}-1-1"
        (self.bundle / "dist").mkdir(parents=True)
        (self.bundle / "dist" / "index.html").write_text("<p>ok</p>\n", encoding="utf-8")
        (self.bundle / "commit.txt").write_text(self.commit + "\n", encoding="utf-8")
        self.digest = run(["bash", str(DIGEST), str(self.bundle)]).stdout.strip()
        self.assertRegex(self.digest, r"^[0-9a-f]{64}$")

        self.publish = (
            f"python3 -c 'import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(\"ok\")' "
            f"'{self.marker}'"
        )
        self.bad_publish = "exit 7"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return run(["git", *args], cwd=cwd, check=False)

    def _request(self, **overrides) -> dict:
        request = {
            "repository": "AIFreedomTrustFederation/c-848263",
            "ref": "refs/heads/main",
            "sha": self.commit,
            "bundle_id": f"{self.commit}-1-1",
            "bundle_sha256": self.digest,
        }
        request.update({"expires_at": int(time.time()) + 300,
                        "verification_receipt_sha256": "a" * 64})
        request.update(overrides)
        raw = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        request["authorization"] = hmac.new(self.key, b"aift.cortex.release-authorization.v1\x00" + raw,
                                            hashlib.sha256).hexdigest()
        return request

    def _write_request(self, request: dict) -> Path:
        path = self.tmp / "request.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        return path

    def _run(self, request_path: Path, publish: str | None = None, **extra) -> subprocess.CompletedProcess:
        return run([
            sys.executable, str(BROKER),
            "--request", str(request_path),
            "--authorization-key-file", str(self.key_file),
            "--state", str(self.state),
            "--enable-publish",
            "--store", str(self.store),
            "--digest-script", str(DIGEST),
            "--publish-command", publish or self.publish,
            "--fixture-mode",
            "--repo-url", str(self.bare),
            "--out", str(self.out),
            *extra,
        ])

    def test_valid_main_release_publishes_and_receipts(self) -> None:
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads(self.out.read_text())
        self.assertEqual(receipt["schema"], "aift.main-release-receipt.v1")
        self.assertEqual(receipt["commit"], self.commit)
        self.assertEqual(receipt["main_tip"], self.commit)
        self.assertEqual(receipt["bundle_sha256"], self.digest)
        self.assertTrue(receipt["fixture_only"])
        self.assertEqual(receipt["main_verification"], "local-fixture")
        self.assertTrue(self.marker.is_file())
        # The immutable store entry must still be the original.
        self.assertEqual(run(["bash", str(DIGEST), str(self.bundle)]).stdout.strip(), self.digest)

    def _stage_fixture(self, invalid=False):
        marker = self.bundle / "dist/release-marker.json"
        marker.write_text(json.dumps({"commit": self.commit,
                                     "repository": "AIFreedomTrustFederation/c-848263"}))
        files = [{"path": p.name, "size": p.stat().st_size,
                  "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                 for p in sorted((self.bundle / "dist").iterdir())]
        if invalid:
            files[0]["sha256"] = "0" * 64
        (self.bundle / "preflight.json").write_text(json.dumps({
            "schema": "aift.public-artifact-preflight.v1", "passed": True,
            "errors": [], "files": files}))
        self.digest = run(["bash", str(DIGEST), str(self.bundle)]).stdout.strip()
        target = self.tmp / "private-staging"
        target.mkdir(mode=0o700)
        command = [sys.executable, str(BROKER), "--request", str(self._write_request(self._request())),
                   "--authorization-key-file", str(self.key_file), "--state", str(self.state),
                   "--enable-publish", "--store", str(self.store), "--digest-script", str(DIGEST),
                   "--stage-store", str(target), "--fixture-mode", "--repo-url", str(self.bare),
                   "--out", str(self.out)]
        return target, command

    def test_relative_staging_path_does_not_consume_reservation(self):
        target, command = self._stage_fixture()
        command[command.index("--stage-store") + 1] = target.name
        result = run(command, cwd=self.tmp)
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("absolute real directory", result.stdout)
        self.assertFalse((self.state / (self.commit + ".reserved.json")).exists())
        command[command.index("--stage-store") + 1] = str(target)
        self.assertEqual(run(command).returncode, 0)

    def test_fixed_broker_staging_uses_existing_inventory_gate(self):
        target, command = self._stage_fixture()
        result = run(command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(self.out.read_text())
        self.assertEqual(receipt["schema"], "aift.cortex.broker-stage-receipt.v1")
        self.assertEqual(receipt["outcome"], "STAGED_NOT_PUBLISHED")
        self.assertFalse(receipt["release_authorized"])
        self.assertEqual(receipt["ref"], "refs/heads/main")
        self.assertNotIn("stage_receipt_mac", receipt)
        files = json.loads((self.bundle / "preflight.json").read_text())["files"]
        expected_root = hashlib.sha256("\n".join(sorted(
            f"{item['path']}\n{item['size']}\n{item['sha256']}" for item in files)).encode()).hexdigest()
        self.assertEqual(receipt["served_root_sha256"], expected_root)
        staged = Path(receipt["staged_path"])
        self.assertEqual(staged.parent, target)
        self.assertEqual((staged / "index.html").read_bytes(),
                         (self.bundle / "dist/index.html").read_bytes())
        self.assertFalse((staged / "commit.txt").exists())
        self.assertFalse(self.marker.exists())
        self.assertEqual(run(command).returncode, 4)

    def test_live_stage_adapter_binds_mac_and_actual_root(self):
        target, _ = self._stage_fixture()
        spec = importlib.util.spec_from_file_location("broker_stage_auth", BROKER)
        broker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(broker)
        spec = importlib.util.spec_from_file_location("contract_stage_auth",
                    HERE.parent / "cortex" / "promotion_contract.py")
        contract = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(contract)
        request = self._request()
        stage_key = b"fixture-separate-stage-receipt-key"
        api = mock.Mock()
        api.request.return_value = {"ref": "refs/heads/main",
                                    "object": {"type": "commit", "sha": self.commit}}
        with mock.patch.object(broker, "verify_provenance", return_value={"fixture": True}):
            with self.assertRaisesRegex(broker.BrokerError, "distinct broker receipt key"):
                broker.handle_request(request, self.store, DIGEST, None, authorization_key=self.key,
                                      state=self.state, app_api=api, provenance={},
                                      producer_keys={}, verifier_keys={}, stage_store=target,
                                      stage_receipt_key=self.key)
            receipt = broker.handle_request(request, self.store, DIGEST, None, authorization_key=self.key,
                                      state=self.state, app_api=api, provenance={},
                                      producer_keys={}, verifier_keys={}, stage_store=target,
                                      stage_receipt_key=stage_key)
        base = {k: request[k] for k in contract.SUBJECT - {"preflight_sha256", "served_root_sha256"}}
        subject = contract.subject_from_stage(receipt, base, (self.bundle / "preflight.json").read_bytes(),
                                              receipt["served_root_sha256"], stage_key=stage_key)
        self.assertEqual(subject["sha"], self.commit)
        self.assertFalse(receipt["release_authorized"])
        with self.assertRaisesRegex(contract.Rejected, "authentication"):
            contract.subject_from_stage(dict(receipt, staged_path="/altered"), base,
                        (self.bundle / "preflight.json").read_bytes(), receipt["served_root_sha256"],
                        stage_key=stage_key)

    def test_busy_stage_store_does_not_reserve_and_retry_succeeds(self):
        target, command = self._stage_fixture()
        with (target / ".publish.lock").open("w") as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            result = run(command)
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertFalse((self.state / (self.commit + ".reserved.json")).exists())
        self.assertEqual(run(command).returncode, 0)

    def test_final_main_lookup_cannot_outlive_authorization(self):
        spec = importlib.util.spec_from_file_location("broker_freshness", BROKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        now = int(time.time())
        request = self._request(expires_at=now + 1)
        target = self.tmp / "private-staging"
        target.mkdir(mode=0o700)
        clock = [now]
        calls = [0]
        def lookup(*args):
            calls[0] += 1
            if calls[0] == 2:
                clock[0] = now + 2
            return self.commit
        with mock.patch.object(module.time, "time", side_effect=lambda: clock[0]), \
             mock.patch.object(module, "verify_main", side_effect=lookup):
            with self.assertRaisesRegex(module.BrokerError, "expired"):
                module.handle_request(request, self.store, DIGEST, None,
                                      repo_url=str(self.bare), authorization_key=self.key,
                                      state=self.state, fixture_mode=True, stage_store=target)
        self.assertEqual(calls[0], 2)
        self.assertFalse((self.state / (self.commit + ".reserved.json")).exists())

    def test_receipt_copy_failure_does_not_misreport_completed_staging(self):
        target, command = self._stage_fixture()
        self.out.mkdir()
        result = run(command)
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["outcome"], "STAGED_NOT_PUBLISHED")
        self.assertIn("recover completed receipt from stdout; do not retry", result.stderr)
        self.assertTrue(any(p.is_dir() for p in target.iterdir()))
        self.assertEqual(run(command).returncode, 4)

    def test_fixed_staging_rejects_invalid_inventory_even_with_matching_bundle_hash(self):
        target, command = self._stage_fixture(invalid=True)
        result = run(command)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse(any(p.is_dir() for p in target.iterdir()))
        self.assertFalse(self.marker.exists())

    def test_live_shell_publish_is_disabled_before_credentials(self):
        result = run([sys.executable, str(BROKER),
                      "--request", str(self._write_request(self._request())),
                      "--authorization-key-file", str(self.key_file),
                      "--state", str(self.state), "--enable-publish",
                      "--store", str(self.store), "--digest-script", str(DIGEST),
                      "--publish-command", self.publish])
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("live publication disabled", result.stdout)
        self.assertFalse(self.marker.exists())

    def test_feature_branch_is_rejected_before_publish(self) -> None:
        request_path = self._write_request(self._request(ref="refs/heads/feature"))
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("refs/heads/main", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_stale_commit_is_rejected(self) -> None:
        # Move main forward without changing the request.
        (self.work / "next.txt").write_text("next\n", encoding="utf-8")
        self._git("add", "next.txt", cwd=self.work)
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-q", "-m", "next", cwd=self.work)
        self._git("push", "-q", "origin", "main", cwd=self.work)
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("not the current main tip", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_digest_mismatch_is_rejected_before_publish(self) -> None:
        request_path = self._write_request(self._request(bundle_sha256="0" * 64))
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("bundle digest", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_tampered_bundle_is_rejected_before_publish(self) -> None:
        (self.bundle / "dist" / "index.html").write_text("<p>tampered</p>\n", encoding="utf-8")
        request_path = self._write_request(self._request())
        result = self._run(request_path)
        self.assertEqual(result.returncode, 4)
        self.assertIn("bundle digest", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())

    def test_failed_publish_leaves_no_receipt(self) -> None:
        request_path = self._write_request(self._request())
        result = self._run(request_path, publish=self.bad_publish)
        self.assertEqual(result.returncode, 4)
        self.assertIn("publish command failed", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.bad_marker.exists())

    def test_webhook_accepts_valid_signature(self) -> None:
        payload = json.dumps(self._request()).encode()
        secret = self.webhook_key
        signature = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        result = run([
            sys.executable, str(BROKER),
            "--authorization-key-file", str(self.key_file),
            "--state", str(self.state),
            "--enable-publish",
            "--store", str(self.store),
            "--digest-script", str(DIGEST),
            "--publish-command", self.publish,
            "--fixture-mode",
            "--repo-url", str(self.bare),
            "--out", str(self.out),
            "--webhook-secret-file", str(self.webhook_file),
            "--signature", signature,
            "--payload", payload.decode(),
        ])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(self.out.exists())
        self.assertTrue(self.marker.is_file())

    def test_webhook_rejects_bad_signature(self) -> None:
        payload = json.dumps(self._request()).encode()
        secret = self.webhook_key
        signature = "sha256=" + hmac.new(b"wrong", payload, hashlib.sha256).hexdigest()
        result = run([
            sys.executable, str(BROKER),
            "--authorization-key-file", str(self.key_file),
            "--state", str(self.state),
            "--enable-publish",
            "--store", str(self.store),
            "--digest-script", str(DIGEST),
            "--publish-command", self.publish,
            "--fixture-mode",
            "--repo-url", str(self.bare),
            "--out", str(self.out),
            "--webhook-secret-file", str(self.webhook_file),
            "--signature", signature,
            "--payload", payload.decode(),
        ])
        self.assertEqual(result.returncode, 4)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.marker.exists())


    def test_unsigned_and_forged_release_authorizations_are_rejected(self) -> None:
        request = self._request()
        for change in ("missing", "tampered"):
            candidate = dict(request)
            if change == "missing":
                del candidate["authorization"]
            else:
                candidate["verification_receipt_sha256"] = "b" * 64
            result = self._run(self._write_request(candidate))
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertFalse(self.marker.exists())

    def test_expired_authorization_and_wrong_repository_are_rejected(self) -> None:
        for request in (self._request(expires_at=int(time.time()) - 1),
                        self._request(repository="untrusted/other")):
            result = self._run(self._write_request(request))
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertFalse(self.marker.exists())

    def test_app_import_does_not_dirty_pinned_package(self):
        spec = importlib.util.spec_from_file_location("broker_import_clean", BROKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root = self.tmp / "fixture-checkout"
        package = root / "federation_automation"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "evidence.py").write_text("MARKER = True\n")
        (package / "core.py").write_text(
            "APP_ID = " + str(module.FEDERATION_APP_ID) + "\n"
            "OWNER = " + repr(module.REPOSITORY.split("/")[0]) + "\n"
            "READ = {}\n"
            "class App:\n"
            "    def __init__(self, path): pass\n"
            "    def token(self, repo, permissions): return 'fixture-token'\n")
        def git(root, *args):
            if args[0] == "rev-parse":
                return module.AIFT_OS_PIN
            return "unexpected cache" if list(package.rglob("*.pyc")) else ""
        with mock.patch.dict(sys.modules):
            for name in list(sys.modules):
                if name == "federation_automation" or name.startswith("federation_automation."):
                    sys.modules.pop(name)
            with mock.patch.object(module, "_trusted_checkout_git", side_effect=git), \
                 mock.patch.object(sys, "dont_write_bytecode", False):
                for _ in range(2):
                    token, evidence = module._app_api(root, self.key_file)
                    self.assertEqual(token, "fixture-token")
                    self.assertTrue(evidence.MARKER)
                    self.assertFalse(sys.dont_write_bytecode)
                self.assertFalse(list(package.rglob("*.pyc")))
                self.assertFalse((package / "__pycache__").exists())

    def test_trusted_checkout_git_uses_exact_exception_and_rejects_symlink(self):
        spec = importlib.util.spec_from_file_location("broker_git", BROKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(dir=Path.home().resolve(), prefix="aift-trusted-git-") as tmp:
            root = Path(tmp) / "checkout"
            root.mkdir(mode=0o700)
            result = run(["git", "init", str(root)], env={"PATH": os.defpath, "LANG": "C.UTF-8",
                         "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
            self.assertEqual(result.returncode, 0, result.stderr)
            with mock.patch.object(module.subprocess, "run", wraps=subprocess.run) as git:
                self.assertEqual(module._trusted_checkout_git(root, "rev-parse", "--is-inside-work-tree"), "true")
                command = git.call_args.args[0]
                self.assertIn("safe.directory=" + str(root), command)
                self.assertNotIn("safe.directory=*", command)
            alias = Path(tmp) / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaisesRegex(module.BrokerError, "ancestry"):
                module._trusted_checkout_git(alias, "rev-parse", "--is-inside-work-tree")

    def test_bundle_must_bind_requested_commit(self) -> None:
        wrong_id = "0" * 40 + "-1-1"
        shutil.copytree(self.bundle, self.store / wrong_id)
        request = self._request(bundle_id=wrong_id)
        result = self._run(self._write_request(request))
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("bundle id must bind the exact commit", result.stdout)
        self.assertFalse(self.marker.exists())

    def test_replay_is_rejected_across_processes(self) -> None:
        path = self._write_request(self._request())
        first = self._run(path)
        self.assertEqual(first.returncode, 0, first.stdout)
        self.marker.unlink()
        self.out.unlink()
        second = self._run(path)
        self.assertEqual(second.returncode, 4, second.stdout)
        self.assertIn("already reserved", second.stdout)
        self.assertFalse(self.marker.exists())

    def test_failed_attempt_cannot_be_automatically_replayed(self) -> None:
        path = self._write_request(self._request())
        self.assertEqual(self._run(path, publish=self.bad_publish).returncode, 4)
        self.assertEqual(self._run(path).returncode, 4)
        self.assertFalse(self.marker.exists())

    def test_concurrent_release_is_rejected(self) -> None:
        with (self.state / ".publish.lock").open("w") as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            result = self._run(self._write_request(self._request()))
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertIn("another release", result.stdout)
            self.assertFalse(self.marker.exists())

    def test_publish_environment_does_not_inherit_host_secret(self) -> None:
        with mock.patch.dict(os.environ, {"AIFT_PRIVATE_FIXTURE": "synthetic"}):
            result = self._run(self._write_request(self._request()),
                               publish="test -z \"$AIFT_PRIVATE_FIXTURE\" && " + self.publish)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(self.marker.exists())



    def test_live_release_refuses_local_remote_override(self) -> None:
        result = run([sys.executable, str(BROKER),
                      "--request", str(self._write_request(self._request())),
                      "--authorization-key-file", str(self.key_file),
                      "--state", str(self.state), "--enable-publish",
                      "--store", str(self.store), "--digest-script", str(DIGEST),
                      "--stage-store", str(self.tmp / "stage"),
                      "--aift-os-root", str(self.tmp / "inert-os"),
                      "--app-key-file", str(self.tmp / "inert-key"),
                      "--repo-url", str(self.bare)])
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertIn("without remote overrides", result.stdout)
        self.assertFalse(self.marker.exists())

    def test_fixture_refuses_publish_credential_file(self) -> None:
        env = self.tmp / "publish-env.json"
        env.write_text(json.dumps({"CLOUDFLARE_API_TOKEN": "synthetic-fixture-only"}))
        result = run([
            sys.executable, str(BROKER), "--request", str(self._write_request(self._request())),
            "--authorization-key-file", str(self.key_file), "--state", str(self.state),
            "--enable-publish", "--store", str(self.store), "--digest-script", str(DIGEST),
            "--publish-command", self.publish, "--fixture-mode", "--repo-url", str(self.bare),
            "--publish-env", str(env)])
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse(self.marker.exists())

    def test_app_main_read_uses_exact_repository_and_ref(self) -> None:
        spec = importlib.util.spec_from_file_location("sovereign_broker", BROKER)
        broker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(broker)
        api = mock.Mock()
        api.request.return_value = {"ref": "refs/heads/main",
                                    "object": {"type": "commit", "sha": self.commit}}
        self.assertEqual(broker.verify_app_main(api, self.commit), self.commit)
        api.request.assert_called_once_with("GET",
            "/repos/AIFreedomTrustFederation/c-848263/git/ref/heads/main")
        for value in ({"ref": "refs/heads/feature", "object": {"type": "commit", "sha": self.commit}},
                      {"ref": "refs/heads/main", "object": {"type": "tag", "sha": self.commit}},
                      {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "0" * 40}}):
            api.request.return_value = value
            with self.assertRaises(broker.BrokerError):
                broker.verify_app_main(api, self.commit)
        api.request.side_effect = OSError("synthetic network outage")
        with self.assertRaises(broker.BrokerError):
            broker.verify_app_main(api, self.commit)


class ProvenanceTests(unittest.TestCase):
    """Real Ed25519 signatures, synthetic role registry and API; no live keys."""
    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        spec = importlib.util.spec_from_file_location("broker_provenance", BROKER)
        self.broker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.broker)
        self.private = [Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()]
        self.ids = [hashlib.sha256(k.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest() for k in self.private]
        self.hosts = ["fixture-producer", "fixture-verifier"]
        self.registries = [self.registry(i) for i in range(2)]
        self.request = {"repository": self.broker.REPOSITORY, "ref": "refs/heads/main",
                        "sha": "a" * 40, "bundle_id": "a" * 40 + "-1-1",
                        "bundle_sha256": "b" * 64}
        subject = dict(self.request)
        now = int(time.time()) - 1
        self.producer = dict(subject, schema=self.broker.PRODUCER_SCHEMA,
                             host=self.hosts[0], key_id=self.ids[0],
                             completed_at=now, outcome="PASS")
        self.verifier = dict(subject, schema=self.broker.VERIFIER_SCHEMA,
                             host=self.hosts[1], key_id=self.ids[1],
                             completed_at=now, outcome="PASS",
                             checks={k: True for k in self.broker.REQUIRED_CHECKS})
        self.envelopes = self.sign_pair()

    def registry(self, i):
        from cryptography.exceptions import InvalidSignature
        registry = mock.Mock()
        registry.keys = {self.ids[i]: self.private[i].public_key()}
        registry.hosts = {self.ids[i]: self.hosts[i]}
        registry.host_of.side_effect = registry.hosts.get
        def verify(data, signature, key_id):
            try:
                registry.keys[key_id].verify(base64.b64decode(signature, validate=True), data)
                return True
            except (ValueError, KeyError, InvalidSignature):
                return False
        registry.verify.side_effect = verify
        return registry

    def sign(self, stmt, i):
        # Encode independently of broker's helper to detect contract mismatch.
        raw = json.dumps(stmt, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode()
        return {"statement": dict(stmt),
                "signature": base64.b64encode(self.private[i].sign(raw)).decode()}

    def sign_pair(self):
        producer = self.sign(self.producer, 0)
        self.verifier["producer_envelope_sha256"] = self.broker._envelope_digest(producer)
        verifier = self.sign(self.verifier, 1)
        self.request["verification_receipt_sha256"] = self.broker._envelope_digest(verifier)
        return {"producer": producer, "verifier": verifier}

    def verify(self):
        return self.broker.verify_provenance(self.request, self.envelopes, *self.registries)

    def test_real_ed25519_dual_signatures_bind_release(self):
        result = self.verify()
        self.assertEqual(result["producer_key_id"], self.ids[0])
        self.assertEqual(result["verifier_key_id"], self.ids[1])

    def test_tampered_bundle_and_signature_are_rejected(self):
        self.request["bundle_sha256"] = "c" * 64
        with self.assertRaises(self.broker.BrokerError):
            self.verify()
        self.request["bundle_sha256"] = "b" * 64
        self.envelopes["producer"]["signature"] = base64.b64encode(b"x" * 64).decode()
        self.verifier["producer_envelope_sha256"] = self.broker._envelope_digest(self.envelopes["producer"])
        self.envelopes["verifier"] = self.sign(self.verifier, 1)
        self.request["verification_receipt_sha256"] = self.broker._envelope_digest(self.envelopes["verifier"])
        with self.assertRaisesRegex(self.broker.BrokerError, "provenance signature or enrolled host mismatch"):
            self.verify()

    def test_self_verification_and_overlapping_registries_are_rejected(self):
        self.verifier["host"] = self.hosts[0]
        self.envelopes = self.sign_pair()
        with self.assertRaises(self.broker.BrokerError):
            self.verify()
        self.verifier["host"] = self.hosts[1]
        self.envelopes = self.sign_pair()
        self.registries[1].keys[self.ids[0]] = self.private[0].public_key()
        with self.assertRaises(self.broker.BrokerError):
            self.verify()

    def test_failed_checks_and_wrong_countersignature_are_rejected(self):
        self.verifier["checks"]["secret_scan"] = False
        self.envelopes = self.sign_pair()
        with self.assertRaises(self.broker.BrokerError):
            self.verify()
        self.verifier["checks"]["secret_scan"] = True
        self.envelopes = self.sign_pair()
        self.verifier["producer_envelope_sha256"] = "0" * 64
        envelope = self.sign(self.verifier, 1)
        self.envelopes["verifier"] = envelope
        self.request["verification_receipt_sha256"] = self.broker._envelope_digest(envelope)
        with self.assertRaises(self.broker.BrokerError):
            self.verify()

    def test_stale_provenance_and_unbound_verifier_digest_are_rejected(self):
        self.request["verification_receipt_sha256"] = "0" * 64
        with self.assertRaises(self.broker.BrokerError):
            self.verify()
        self.producer["completed_at"] = int(time.time()) - 7200
        self.envelopes = self.sign_pair()
        with self.assertRaises(self.broker.BrokerError):
            self.verify()

    def test_live_broker_rejects_missing_provenance_before_main_lookup(self):
        key = b"synthetic-authorization-key-for-fixture"
        request = dict(self.request, expires_at=int(time.time()) + 300)
        raw = json.dumps(request, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True).encode()
        request["authorization"] = hmac.new(key, self.broker.AUTH_DOMAIN + raw,
                                            hashlib.sha256).hexdigest()
        api = mock.Mock()
        with self.assertRaisesRegex(self.broker.BrokerError, "independently signed"):
            self.broker.handle_request(request, Path("/unused"), Path("/unused"), "false",
                                       authorization_key=key, state=Path("/unused"), app_api=api)
        api.request.assert_not_called()


class VerifierExecutionTests(unittest.TestCase):
    """Exercise real Git, artifact bytes and subprocesses; no live signer."""
    def setUp(self):
        spec = importlib.util.spec_from_file_location("cortex_verifier", HERE / "verify-cortex.py")
        self.verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.verifier)
        self.tmp = Path(tempfile.mkdtemp(prefix="cortex-verifier-test-"))
        self.env = self.verifier.environment(self.tmp)
        self.bundle = self.tmp / "bundle"
        (self.bundle / "dist").mkdir(parents=True)
        self.sha = "a" * 40
        (self.bundle / "commit.txt").write_text(self.sha + "\n")
        (self.bundle / "dist" / "release-marker.json").write_text(
            json.dumps({"commit": self.sha, "repository": self.verifier.REPO}))
        (self.bundle / "dist" / "index.html").write_text("<p>synthetic fixture</p>")
        self.subject = {"repository": self.verifier.REPO, "ref": "refs/heads/main",
                        "sha": self.sha, "bundle_id": self.sha + "-1-1",
                        "bundle_sha256": self.verifier.bundle_digest(self.bundle, self.env)}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_real_bundle_digest_and_marker_validation(self):
        self.verifier.check_bundle(self.bundle, self.subject, self.env)
        (self.bundle / "dist" / "index.html").write_text("modified")
        with self.assertRaisesRegex(self.verifier.Rejected, "digest mismatch"):
            self.verifier.check_bundle(self.bundle, self.subject, self.env)

    def test_wrong_marker_and_subject_are_rejected(self):
        candidate = dict(self.subject, ref="refs/heads/feature")
        with self.assertRaises(self.verifier.Rejected):
            self.verifier.subject_ok(candidate)
        (self.bundle / "commit.txt").write_text("b" * 40 + "\n")
        with self.assertRaisesRegex(self.verifier.Rejected, "commit marker"):
            self.verifier.check_bundle(self.bundle, self.subject, self.env)

    def test_real_git_mirror_checkout_exact_commit(self):
        source = self.tmp / "original"
        source.mkdir()
        for cmd in (["init", "-q", "-b", "main"],
                    ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                     "commit", "--allow-empty", "-qm", "fixture"]):
            subprocess.run(["git", *cmd], cwd=source, check=True, env=self.env)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source,
                                      env=self.env, text=True).strip()
        checkout = self.verifier.clean_source(source, self.tmp / "mirror.git", sha,
                                               self.tmp, self.env, "fixture")
        self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"],
                         cwd=checkout, env=self.env, text=True).strip(), sha)

    def test_failed_command_and_timeout_are_not_pass(self):
        with self.assertRaisesRegex(self.verifier.Rejected, "failed"):
            self.verifier.run(["/bin/false"], self.tmp, self.env, "fixture")
        with self.assertRaisesRegex(self.verifier.Rejected, "timed out"):
            self.verifier.run(["/bin/sleep", "2"], self.tmp, self.env, "fixture", timeout=0.1)

    def test_verifier_environment_does_not_inherit_credentials(self):
        with mock.patch.dict(os.environ, {"SYNTHETIC_PRIVATE_KEY": "fixture"}):
            env = self.verifier.environment(self.tmp)
        self.assertNotIn("SYNTHETIC_PRIVATE_KEY", env)
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(self.verifier.run(
            ["/bin/sh", "-c", 'test -z "$SYNTHETIC_PRIVATE_KEY" && printf clean'],
            self.tmp, env, "fixture", capture=True), b"clean")


class VerifierSupervisorTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("verifier_supervisor", HERE / "supervise-verifier.py")
        self.supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.supervisor)
        self.subject = {"repository": self.supervisor.REPO, "ref": "refs/heads/main",
                        "sha": "a" * 40, "bundle_id": "a" * 40 + "-1-1",
                        "bundle_sha256": "b" * 64}
        self.report = {"schema": "aift.cortex.unsigned-verifier-report.v1",
                       "subject": self.subject, "outcome": "UNSIGNED_CHECKS_PASSED",
                       "checks": {k: True for k in self.supervisor.CHECKS},
                       "dependency_lock_sha256": "c" * 64, "completed_at": 10,
                       "forge_pin": self.supervisor.FORGE_PIN, "release_authorized": False}

    def test_report_shape_does_not_authorize_release(self):
        report = self.supervisor.validate_report(self.report, self.subject, 9, 11)
        self.assertFalse(report["release_authorized"])
        for changes in ({"release_authorized": True}, {"completed_at": 8},
                        {"forge_pin": "0" * 40}, {"checks": {"tests": True}},
                        {"subject": dict(self.subject, sha="0" * 40)}):
            with self.assertRaises(self.supervisor.Rejected):
                self.supervisor.validate_report(dict(self.report, **changes), self.subject, 9, 11)

    def test_real_capture_is_bounded_and_times_out(self):
        rc, raw = self.supervisor.bounded_capture(["/bin/sh", "-c", "printf verified"], 2)
        self.assertEqual((rc, raw), (0, b"verified"))
        with self.assertRaisesRegex(self.supervisor.Rejected, "exceeds limit"):
            self.supervisor.bounded_capture(
                [sys.executable, "-c", "print('x' * 70000)"], 2)
        with self.assertRaisesRegex(self.supervisor.Rejected, "deadline"):
            self.supervisor.bounded_capture(["/bin/sleep", "2"], 0.1)

    def test_systemd_command_requires_nonroot_credential_free_boundary(self):
        from types import SimpleNamespace
        args = SimpleNamespace(**{name: Path("/opt/fixture") / name for name in
                               ("python", "subject", "source_mirror", "forge_mirror",
                                "bundle", "npm_cache", "browser_cache", "gitleaks")})
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        cmd = self.supervisor.unit_command(args, account, "fixture-unit")
        for item in ("User=1001", "Group=1001", "PrivateNetwork=yes",
                     "ProtectSystem=strict", "KillMode=control-group", "-I",
                     "NoNewPrivileges=yes", "RuntimeMaxSec=7200s"):
            self.assertIn(item, cmd)
        self.assertNotIn("--enable-publish", cmd)
        self.assertNotIn("--app-key-file", cmd)
        self.assertNotIn("--authorization-key-file", cmd)
        self.assertIn("--expand-environment=no", cmd)

    def test_supervisor_rejects_ambiguous_cache_and_preserves_dollar_path(self):
        from types import SimpleNamespace
        args = SimpleNamespace(**{name: Path("/opt/fixture") / name for name in
                               ("python", "subject", "source_mirror", "forge_mirror",
                                "bundle", "npm_cache", "browser_cache", "gitleaks")})
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        args.bundle = Path("/opt/releases/$" + "{INVOCATION_ID}")
        command = self.supervisor.unit_command(args, account, "fixture-unit")
        self.assertIn("--expand-environment=no", command)
        self.assertIn(str(args.bundle), command)
        for path in ("/opt/fixture/cache with spaces", "/opt/fixture/x'y'z"):
            args.npm_cache = Path(path)
            with self.assertRaisesRegex(self.supervisor.Rejected, "unsupported character"):
                self.supervisor.unit_command(args, account, "fixture-unit")

    def test_invalid_cache_does_not_enter_service_cleanup(self):
        from types import SimpleNamespace
        import stat
        args = SimpleNamespace(**{name: Path("/opt/fixture") / name for name in
                               ("python", "subject", "source_mirror", "forge_mirror",
                                "bundle", "npm_cache", "browser_cache", "gitleaks")})
        args.npm_cache = Path("/opt/fixture/cache'unsupported")
        args.verifier_user = "fixture"
        args.commissioned_boundary = True
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        private_dir = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=1001)
        with mock.patch.object(self.supervisor.os, "geteuid", return_value=0), \
             mock.patch.object(self.supervisor.pwd, "getpwnam", return_value=account), \
             mock.patch.object(self.supervisor, "root_managed"), \
             mock.patch.object(Path, "lstat", return_value=private_dir), \
             mock.patch.object(self.supervisor, "read_subject", return_value=self.subject), \
             mock.patch.object(self.supervisor, "bounded_capture") as capture, \
             mock.patch.object(self.supervisor, "stop") as stop:
            with self.assertRaisesRegex(self.supervisor.Rejected, "unsupported character"):
                self.supervisor.execute(args)
            capture.assert_not_called()
            stop.assert_not_called()
            args.npm_cache = Path("/opt/fixture/valid-cache")
            capture.side_effect = self.supervisor.Rejected("fixture after launch")
            with self.assertRaisesRegex(self.supervisor.Rejected, "supervised execution interrupted"):
                self.supervisor.execute(args)
            capture.assert_called_once()
            stop.assert_called_once()

    def test_uncommissioned_supervisor_rejects_before_execution(self):
        from types import SimpleNamespace
        with mock.patch.object(self.supervisor.os, "geteuid", return_value=0), \
             mock.patch.object(self.supervisor, "bounded_capture") as capture:
            with self.assertRaises(self.supervisor.Rejected):
                self.supervisor.execute(SimpleNamespace(commissioned_boundary=False))
        capture.assert_not_called()


class PromotionContractTests(unittest.TestCase):
    """Real Ed25519 cryptography, synthetic enrolled roles, no production keys."""
    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from cryptography.exceptions import InvalidSignature
        spec = importlib.util.spec_from_file_location("promotion_contract",
                    HERE.parent / "cortex" / "promotion_contract.py")
        self.contract = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.contract)
        p = self.contract
        self.private = [Ed25519PrivateKey.generate() for _ in range(3)]
        self.roles = []
        for key, host in zip(self.private, ("promotion", "producer", "verifier")):
            pub = key.public_key()
            kid = hashlib.sha256(pub.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest()
            registry = mock.Mock()
            registry.keys = {kid: pub}
            registry.hosts = {kid: host}
            registry.host_of.side_effect = registry.hosts.get
            def verify(data, signature, key_id, keys=registry.keys):
                try:
                    keys[key_id].verify(base64.b64decode(signature, validate=True), data)
                    return True
                except (InvalidSignature, KeyError, ValueError):
                    return False
            registry.verify.side_effect = verify
            self.roles.append(registry)
        files = [{"path": name, "size": len(data), "sha256": p.digest(data)}
                 for name, data in (("index.html", b"hello"), ("release-marker.json", b"{}"),
                                    ("assets/app.js", b"x"))]
        self.preflight = p.canonical({"schema": "aift.public-artifact-preflight.v1",
                                      "passed": True, "errors": [], "files": files})
        self.base = dict(repository=p.REPO, ref="refs/heads/main", sha="a"*40,
                         bundle_id="a"*40+"-1-1", bundle_sha256="b"*64,
                         verification_receipt_sha256="c"*64)
        self.root = p.inventory_root_sha256(files)
        self.key = b"fixture-only-stage-receipt-secret"
        self.receipt = dict(schema="aift.cortex.broker-stage-receipt.v1", outcome="STAGED_NOT_PUBLISHED",
                            fixture_only=False, release_authorized=False, commit=self.base["sha"],
                            preflight_sha256=p.digest(self.preflight), served_root_sha256=self.root,
                            **{k:self.base[k] for k in ("repository","ref","bundle_id","bundle_sha256",
                                                       "verification_receipt_sha256")})
        self.receipt["stage_receipt_mac"] = p.stage_mac(self.receipt, self.key)
        self.subject = p.subject_from_stage(self.receipt, self.base, self.preflight, self.root, stage_key=self.key)
        self.statement = dict(self.subject, schema=p.SCHEMA, action="promote",
                              key_id=next(iter(self.roles[0].keys)), host="promotion",
                              issued_at=100, expires_at=200)

    def sign(self, statement=None):
        p = self.contract
        stmt = self.statement if statement is None else statement
        return {"statement": stmt, "signature": base64.b64encode(
                    self.private[0].sign(p.DOMAIN + p.canonical(stmt))).decode()}

    def verify(self, envelope=None, **kw):
        p = self.contract
        return p.verify_promotion(envelope or self.sign(), self.subject,
                                  kw.get("root", self.root), kw.get("main", self.base["sha"]),
                                  *kw.get("roles", self.roles), now=kw.get("now", 150))

    def test_real_signature_and_durable_one_attempt_per_commit(self):
        p = self.contract
        accepted = self.verify()
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            p.reserve_promotion(state, self.subject, accepted)
            record = json.loads((state / (self.base["sha"] + ".promotion-reserved.json")).read_text())
            self.assertEqual(record["authorization_id"], accepted)
            self.assertEqual(record["outcome"], "RESERVED_NOT_PUBLISHED")
            with self.assertRaisesRegex(p.Rejected, "already reserved"):
                p.reserve_promotion(state, self.subject, "f"*64)

    def test_promotion_rejects_substitution_stale_main_and_expiry(self):
        p = self.contract
        for name in ("bundle_sha256", "preflight_sha256", "served_root_sha256", "verification_receipt_sha256"):
            with self.subTest(name=name), self.assertRaisesRegex(p.Rejected, "subject mismatch"):
                self.verify(self.sign(dict(self.statement, **{name:"f"*64})))
        for kw in ({"root":"e"*64}, {"main":"e"*40}, {"now":200},
                   {"roles":[self.roles[0],self.roles[0],self.roles[2]]}):
            with self.subTest(kw=str(kw)), self.assertRaises(p.Rejected):
                self.verify(**kw)
        with self.assertRaises(p.Rejected):
            self.verify(self.sign(dict(self.statement, action="stage")))

    def test_signed_rollback_binds_active_transition_and_has_separate_replay_hold(self):
        p = self.contract
        active = {"active_sha":"d"*40, "active_root_sha256":"e"*64,
                  "active_transition_id":"f"*64}
        main = "1"*40
        stmt = dict(self.statement, schema=p.ROLLBACK_SCHEMA, action="rollback",
                    main_sha=main, **active)
        env = {"statement":stmt, "signature":base64.b64encode(
                    self.private[0].sign(p.ROLLBACK_DOMAIN + p.canonical(stmt))).decode()}
        accepted = p.verify_rollback(env, self.subject, self.root, main, active, *self.roles, now=150)
        for changed in (dict(active, active_sha="0"*40), dict(active, active_transition_id="2"*64)):
            with self.assertRaisesRegex(p.Rejected, "subject mismatch"):
                p.verify_rollback(env, self.subject, self.root, main, changed, *self.roles, now=150)
        with self.assertRaises(p.Rejected):
            p.verify_rollback(env, self.subject, self.root, "3"*40, active, *self.roles, now=150)
        with self.assertRaises(p.Rejected):
            p.verify_rollback(self.sign(), self.subject, self.root, main, active, *self.roles, now=150)
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            p.reserve_promotion(state, self.subject, self.verify())
            p.reserve_promotion(state, self.subject, accepted,
                                active_transition_id=active["active_transition_id"])
            with self.assertRaisesRegex(p.Rejected, "already reserved"):
                p.reserve_promotion(state, self.subject, "4"*64,
                                    active_transition_id=active["active_transition_id"])

    def test_stage_mac_and_fixture_rejection(self):
        p = self.contract
        for receipt in (dict(self.receipt, served_root_sha256="d"*64),
                        dict(self.receipt, fixture_only=True)):
            with self.assertRaisesRegex(p.Rejected, "authentication"):
                p.subject_from_stage(receipt, self.base, self.preflight, self.root, stage_key=self.key)
        fixture = dict(self.receipt, fixture_only=True)
        fixture.pop("stage_receipt_mac")
        fixture["stage_receipt_mac"] = p.stage_mac(fixture, self.key)
        with self.assertRaisesRegex(p.Rejected, "non-live"):
            p.subject_from_stage(fixture, self.base, self.preflight, self.root, stage_key=self.key)


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aift-worker-test-"))
        self.workspace_root = self.tmp / "workspaces"
        self.artifact_out = self.tmp / "artifacts"
        self.receipt = self.tmp / "receipt.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, job: dict, isolation: str = "off") -> subprocess.CompletedProcess:
        job_path = self.tmp / "job.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        return run([
            sys.executable, str(WORKER),
            "--job", str(job_path),
            "--workspace-root", str(self.workspace_root),
            "--artifact-out", str(self.artifact_out),
            "--receipt", str(self.receipt),
            "--isolation", isolation,
        ])

    def test_successful_job_copies_artifacts_and_receipt_hides_command(self) -> None:
        job = {
            "job_id": "build-1",
            "command": "printf 'artifact\\n' > out.txt; printf 'TOP-SECRET\\n' > stdout.txt",
            "artifact_paths": ["out.txt"],
            "timeout": 10,
        }
        result = self._run(job)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["schema"], "aift.worker-receipt.v1")
        self.assertEqual(receipt["event"], "SUCCEEDED")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["artifacts"][0]["path"], "out.txt")
        self.assertEqual((self.artifact_out / "out.txt").read_text(), "artifact\n")
        self.assertNotIn("TOP-SECRET", self.receipt.read_text())
        self.assertTrue((self.tmp / "workspaces" / "build-1.log").is_file())
        self.assertEqual((self.tmp / "workspaces" / "build-1.log").stat().st_mode & 0o777, 0o600)
        # The workspace is removed unless kept.
        self.assertFalse((self.workspace_root / "build-1").exists())

    def test_failed_job_writes_failed_receipt_and_no_success(self) -> None:
        job = {
            "job_id": "build-fail",
            "command": "printf 'x\\n' > out.txt; exit 3",
            "artifact_paths": ["out.txt"],
        }
        result = self._run(job)
        self.assertEqual(result.returncode, 1)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["event"], "FAILED")
        self.assertEqual(receipt["exit_code"], 3)
        self.assertFalse(self.receipt.read_text().find("TOP-SECRET") >= 0)

    def test_timeout_is_reported(self) -> None:
        job = {
            "job_id": "build-slow",
            "command": "sleep 5",
            "timeout": 1,
            "artifact_paths": ["out.txt"],
        }
        result = self._run(job)
        self.assertEqual(result.returncode, 1)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["event"], "TIMEOUT")

    def test_invalid_job_id_and_command_are_rejected(self) -> None:
        for job in ({"job_id": "../evil", "command": "true"},
                    {"job_id": "ok", "command": ""}):
            result = self._run(job)
            self.assertEqual(result.returncode, 4)
            self.assertFalse(self.receipt.exists())

    def test_symlink_artifact_is_rejected(self) -> None:
        job = {
            "job_id": "build-link",
            "command": "printf 'target\\n' > target.txt; ln -s target.txt link.txt",
            "artifact_paths": ["link.txt"],
        }
        result = self._run(job)
        self.assertEqual(result.returncode, 4)
        self.assertFalse(self.receipt.exists())


    def test_workspace_escape_and_absolute_cwd_are_rejected(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        marker = outside / "marker"
        for n, cwd in enumerate(("../../outside", str(outside))):
            result = self._run({"job_id": f"escape-{n}", "command": "touch marker", "cwd": cwd})
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertFalse(marker.exists())
            self.assertFalse(self.receipt.exists())

    def test_artifact_parent_and_symlink_component_are_rejected(self) -> None:
        secret = self.tmp / "outside.txt"
        secret.write_text("synthetic private fixture")
        for n, rel in enumerate(("../../outside.txt", str(secret), "link/outside.txt")):
            result = self._run({"job_id": f"artifact-escape-{n}",
                                "command": f"ln -s '{self.tmp}' link",
                                "artifact_paths": [rel]})
            self.assertEqual(result.returncode, 4, result.stdout)
            self.assertFalse(self.receipt.exists())
            self.assertEqual(secret.read_text(), "synthetic private fixture")

    def test_environment_not_inherited_or_overridable(self) -> None:
        with mock.patch.dict(os.environ, {"AIFT_PRIVATE_FIXTURE": "synthetic"}):
            result = self._run({"job_id": "env-clean", "command": "test -z \"$AIFT_PRIVATE_FIXTURE\""})
        self.assertEqual(result.returncode, 0, result.stdout)
        self.receipt.unlink()
        result = self._run({"job_id": "env-override", "command": "true",
                            "env": {"PATH": "/untrusted"}})
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse(self.receipt.exists())

    def test_systemd_path_constructs_nonroot_unit_without_nameerror(self) -> None:
        # Unit-level command wiring only, not real host isolation acceptance.
        spec = importlib.util.spec_from_file_location("sovereign_worker", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        workspace = self.tmp / "unit"
        workspace.mkdir()
        log = workspace / "log"
        log.touch()
        with mock.patch.object(module, "_systemd_available", return_value=True), \
             mock.patch.object(module, "_unshare_available", return_value=True), \
             mock.patch.object(module.os, "geteuid", return_value=1001), \
             mock.patch.object(module.os, "getegid", return_value=1001), \
             mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run_mock:
            code, info = module._run_job("unit-test", "true", workspace, None, None,
                                         10, "on", "100%", "1G", 32, log)
        self.assertEqual(code, 0)
        self.assertEqual(info["executor"], "systemd-run")
        command = run_mock.call_args.args[0]
        self.assertIn("aift-worker-unit-test", command)
        self.assertIn("--expand-environment=no", command)
        self.assertNotIn("--collect", command)
        self.assertIn("User=1001", command)
        self.assertIn("NoNewPrivileges=yes", command)
        self.assertIn("RuntimeMaxSec=10s", command)
        self.assertIn("KillMode=control-group", command)
        self.assertIn("ProtectHome=yes", command)
        self.assertIn("-i", command)


    def test_second_signal_during_systemd_stop_is_unconfirmed(self):
        spec = importlib.util.spec_from_file_location("worker_stop", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.object(module.subprocess, "run",
                               side_effect=module.WorkerInterrupted("second signal")):
            with self.assertRaises(module.CleanupUnconfirmed):
                module._stop_systemd_unit("fixture", {})

    def test_nonzero_systemd_client_requires_confirmed_stop(self):
        spec = importlib.util.spec_from_file_location("worker_nonzero", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        workspace = self.tmp / "unit-error"
        workspace.mkdir()
        log = self.tmp / "unit-error.log"
        log.touch()
        with mock.patch.object(module, "_systemd_available", return_value=True), \
             mock.patch.object(module, "_unshare_available", return_value=True), \
             mock.patch.object(module.os, "geteuid", return_value=1001), \
             mock.patch.object(module.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 7)), \
             mock.patch.object(module, "_terminal_systemd_result", return_value=None), \
             mock.patch.object(module, "_stop_systemd_unit",
                               side_effect=module.CleanupUnconfirmed("unconfirmed")) as stop:
            with self.assertRaises(module.CleanupUnconfirmed):
                module._run_job("unit-error", "false", workspace, None, None,
                                10, "on", "100%", "1G", 32, log)
            stop.assert_called_once()
        with mock.patch.object(module, "_systemd_available", return_value=True), \
             mock.patch.object(module, "_unshare_available", return_value=True), \
             mock.patch.object(module.os, "geteuid", return_value=1001), \
             mock.patch.object(module.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 7)), \
             mock.patch.object(module, "_terminal_systemd_result", return_value="exit-code"), \
             mock.patch.object(module, "_stop_systemd_unit") as stop:
            code, _ = module._run_job("unit-error", "false", workspace, None, None,
                                      10, "on", "100%", "1G", 32, log)
            self.assertEqual(code, 7)
            stop.assert_called_once()

    def test_systemd_deadline_is_timeout_not_exit_failure(self):
        spec = importlib.util.spec_from_file_location("worker_deadline", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        workspace = self.tmp / "unit-timeout"
        workspace.mkdir()
        log = self.tmp / "unit-timeout.log"
        log.touch()
        for outcome in ("timeout", None):
            with mock.patch.object(module, "_systemd_available", return_value=True), \
                 mock.patch.object(module, "_unshare_available", return_value=True), \
                 mock.patch.object(module.os, "geteuid", return_value=1001), \
                 mock.patch.object(module.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 1)), \
                 mock.patch.object(module, "_terminal_systemd_result", return_value=outcome), \
                 mock.patch.object(module, "_stop_systemd_unit") as stop:
                expected = subprocess.TimeoutExpired if outcome else module.CleanupUnconfirmed
                with self.assertRaises(expected):
                    module._run_job("unit-timeout", "sleep 10", workspace, None, None,
                                    1, "on", "100%", "1G", 32, log)
                stop.assert_called_once()

    def test_terminal_unit_parser_refuses_running_or_missing_unit(self):
        spec = importlib.util.spec_from_file_location("worker_unit_result", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        output = "LoadState=loaded\nActiveState=failed\nSubState=failed\nResult=timeout\nMainPID=0\nControlPID=0\n"
        for data, expected in ((output, "timeout"), (output.replace("MainPID=0", "MainPID=12"), None),
                               (output.replace("LoadState=loaded", "LoadState=not-found"), None),
                               (output.replace("Result=timeout", "Result=exit-code"), "exit-code")):
            with mock.patch.object(module.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, stdout=data)):
                self.assertEqual(module._terminal_systemd_result("fixture", {}), expected)

    def test_artifact_conflict_does_not_publish_partial_output(self):
        self.artifact_out.mkdir(exist_ok=True)
        (self.artifact_out / "z.txt").write_text("original")
        result = self._run({"job_id": "artifact-conflict",
                            "command": "printf a > a.txt; printf z > z.txt",
                            "artifact_paths": ["a.txt", "z.txt"]})
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse((self.artifact_out / "a.txt").exists())
        self.assertEqual((self.artifact_out / "z.txt").read_text(), "original")
        self.assertFalse(self.receipt.exists())

    def test_artifact_link_failure_rolls_back_only_created_files(self):
        spec = importlib.util.spec_from_file_location("worker_artifact", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        source = self.tmp / "artifact-source"
        source.mkdir()
        target = self.tmp / "artifact-target"
        target.mkdir()
        (source / "a").write_text("a")
        (source / "z").write_text("z")
        real_link = os.link
        def conflict(src, dst, **kwargs):
            if Path(dst).name == "z":
                Path(dst).write_text("competing")
                raise FileExistsError("fixture collision")
            return real_link(src, dst, **kwargs)
        with mock.patch.object(module.os, "link", side_effect=conflict):
            with self.assertRaises(FileExistsError):
                module._copy_artifacts(source, target, ["a", "z"])
        self.assertFalse((target / "a").exists())
        self.assertEqual((target / "z").read_text(), "competing")

    def test_timeout_terminates_background_process_group(self) -> None:
        marker = self.tmp / "late-write"
        result = self._run({"job_id": "kill-timeout",
                            "command": f"(sleep 2; touch '{marker}') & wait",
                            "timeout": 1})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(json.loads(self.receipt.read_text())["event"], "TIMEOUT")
        time.sleep(2)
        self.assertFalse(marker.exists())

    def test_success_terminates_leftover_fixture_process(self) -> None:
        marker = self.tmp / "leftover-write"
        result = self._run({"job_id": "kill-leftover",
                            "command": f"(sleep 1; touch '{marker}') &"})
        self.assertEqual(result.returncode, 0, result.stdout)
        time.sleep(1.5)
        self.assertFalse(marker.exists())

    def test_terminal_receipt_link_signal_keeps_committed_outcome(self):
        spec = importlib.util.spec_from_file_location("worker_terminal", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        shutdown = module.Shutdown()
        old = signal.signal(signal.SIGTERM, shutdown.interrupt)
        real_link = os.link
        def interrupt_after_link(src, dst, **kwargs):
            result = real_link(src, dst, **kwargs)
            if Path(dst) == self.receipt:
                os.kill(os.getpid(), signal.SIGTERM)
            return result
        try:
            with mock.patch.object(module.os, "link", side_effect=interrupt_after_link):
                receipt = module.handle_job({"job_id": "terminal-signal", "command": "true"},
                                            self.workspace_root, self.artifact_out, self.receipt,
                                            False, "off", shutdown.begin_finalization)
            self.assertEqual(receipt["event"], "SUCCEEDED")
            self.assertEqual(json.loads(self.receipt.read_text()), receipt)
            self.assertTrue(shutdown.finalizing)
        finally:
            signal.signal(signal.SIGTERM, old)

    def test_timeout_receipt_sync_failure_retains_workspace(self):
        spec = importlib.util.spec_from_file_location("worker_timeout_sync", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        real_sync = os.fsync
        def sync(fd):
            import stat
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("fixture directory sync failure")
            return real_sync(fd)
        with mock.patch.object(module.os, "fsync", side_effect=sync):
            with self.assertRaises(module.CleanupUnconfirmed):
                module.handle_job({"job_id": "timeout-sync", "command": "sleep 5", "timeout": 1},
                                  self.workspace_root, self.artifact_out, self.receipt, False, "off")
        self.assertTrue((self.workspace_root / "timeout-sync").is_dir())
        self.assertEqual(json.loads(self.receipt.read_text())["event"], "TIMEOUT")

    def test_artifact_receipt_path_collision_rejected_before_export(self):
        self.receipt = self.artifact_out / "receipt.json"
        result = self._run({"job_id": "receipt-collision", "command": "printf bad > receipt.json; printf a > a.txt",
                            "artifact_paths": ["receipt.json", "a.txt"]})
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse(self.receipt.exists())
        self.assertFalse((self.artifact_out / "a.txt").exists())

    def test_shutdown_interrupts_before_but_not_during_finalization(self):
        spec = importlib.util.spec_from_file_location("worker_shutdown", WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        shutdown = module.Shutdown()
        with self.assertRaises(module.WorkerInterrupted):
            shutdown.interrupt(signal.SIGINT, None)
        shutdown.begin_finalization()
        shutdown.interrupt(signal.SIGTERM, None)
        shutdown.interrupt(signal.SIGINT, None)

    def test_existing_receipt_is_not_overwritten(self) -> None:
        self.receipt.write_text("previous evidence")
        marker = self.tmp / "must-not-run"
        result = self._run({"job_id": "old-receipt", "command": f"touch '{marker}'"})
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertEqual(self.receipt.read_text(), "previous evidence")
        self.assertFalse(marker.exists())

    def test_nonfinite_timeout_is_rejected(self) -> None:
        result = self._run({"job_id": "bad-deadline", "command": "true", "timeout": "nan"})
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse(self.receipt.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)