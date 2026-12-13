#!/usr/bin/env python3
"""Independent Cortex rebuild/check runner. No signing or publishing credentials.

Run on a dedicated, disposable, network-restricted verifier account/host with
pre-provisioned offline npm cache, Node 22, gitleaks 8.30.1 and Playwright
1.63.0/Chromium. The report is deliberately UNSIGNED and cannot authorize the
broker. A separately trusted signer must authenticate the real execution.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = "AIFreedomTrustFederation/c-848263"
FORGE_PIN = "300d3e7bfb6279de551f833cc699f3f8d129c376"
FIELDS = {"repository", "ref", "sha", "bundle_id", "bundle_sha256"}
CHECKS = {"source_binding", "bundle_digest", "dependency_lock", "tests",
          "secret_scan", "browser_acceptance"}
DIGEST = Path(__file__).resolve().with_name("cortex-bundle-digest.sh")
TOOL_PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_INPUT = 65536


class Rejected(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Rejected(message)


def subject_ok(subject):
    require(isinstance(subject, dict) and set(subject) == FIELDS, "invalid release subject fields")
    require(subject["repository"] == REPO and subject["ref"] == "refs/heads/main",
            "wrong repository or ref")
    sha = subject["sha"]
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha), "invalid source SHA")
    bid = subject["bundle_id"]
    require(isinstance(bid, str) and re.fullmatch(sha + r"-[0-9]+-[0-9]+", bid),
            "bundle ID does not bind source SHA")
    digest = subject["bundle_sha256"]
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "invalid bundle SHA-256")
    return subject


def read_subject(path):
    require(path.is_file() and not path.is_symlink(), "subject must be a regular file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT + 1)
    require(len(raw) <= MAX_INPUT, "subject too large")
    return subject_ok(json.loads(raw))


def environment(home):
    return {"PATH": TOOL_PATH, "HOME": str(home), "TMPDIR": str(home),
            "LANG": "C.UTF-8", "CI": "true", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1", "NPM_CONFIG_AUDIT": "false",
            "NPM_CONFIG_FUND": "false", "NPM_CONFIG_UPDATE_NOTIFIER": "false"}


def stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def run(argv, cwd, env, label, timeout=300, capture=False):
    # Never emit dependency, source, scanner or browser logs to the ledger.
    # Capture only small known tool output via an owner-private temporary file.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=output if capture else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise Rejected(label + " timed out") from exc
        finally:
            stop_group(proc)
        require(rc == 0, label + " failed")
        if capture:
            output.seek(0)
            data = output.read(8 * 1024 * 1024 + 1)
            require(len(data) <= 8 * 1024 * 1024, label + " output exceeds limit")
            return data
    return b""


def git(args, cwd, env, label, capture=False):
    return run(["git", "-c", "core.hooksPath=/dev/null", *args],
               cwd, env, label, capture=capture)


def regular_directory(path):
    require(path.is_absolute() and path.is_dir() and not path.is_symlink(),
            "expected absolute real directory")
    return path.resolve()


def clean_source(mirror, target, sha, root, env, label):
    mirror = regular_directory(mirror)
    # Local mirrors are provisioned by the operator from authenticated sources.
    # The live broker separately re-reads canonical main through the App.
    git(["clone", "--mirror", "--no-local", "--", str(mirror), str(target)],
        root, env, label + " mirror clone")
    git(["--git-dir", str(target), "fsck", "--full", "--strict", "--no-reflogs"],
        root, env, label + " Git integrity")
    # A mirror must contain the full reachable history, not a shallow snapshot.
    shallow = git(["--git-dir", str(target), "rev-parse", "--is-shallow-repository"],
                  root, env, label + " history", capture=True).strip()
    require(shallow == b"false", label + " shallow history rejected")
    checkout = target.with_name(target.name + "-checkout")
    git(["--git-dir", str(target), "worktree", "add", "--detach", str(checkout), sha],
        root, env, label + " checkout")
    actual = git(["rev-parse", "HEAD"], checkout, env, label + " SHA", capture=True).decode().strip()
    require(actual == sha, label + " exact SHA mismatch")
    require(not git(["status", "--porcelain", "--untracked-files=all"], checkout,
                    env, label + " clean checkout", capture=True).strip(),
            label + " checkout not clean")
    return checkout


def bundle_digest(bundle, env):
    result = run(["bash", str(DIGEST), str(bundle)], bundle.parent, env,
                 "bundle digest", timeout=120, capture=True).decode().strip()
    require(re.fullmatch(r"[0-9a-f]{64}", result), "invalid computed digest")
    return result


def check_bundle(bundle, subject, env):
    require(bundle.is_dir() and not bundle.is_symlink(), "invalid bundle directory")
    marker = bundle / "commit.txt"
    release_marker = bundle / "dist" / "release-marker.json"
    for path in (marker, release_marker):
        require(path.is_file() and not path.is_symlink(), "missing regular release marker")
    require(marker.read_bytes() == (subject["sha"] + "\n").encode(), "commit marker mismatch")
    require(json.loads(release_marker.read_bytes()) ==
            {"commit": subject["sha"], "repository": REPO}, "release marker mismatch")
    require(bundle_digest(bundle, env) == subject["bundle_sha256"], "bundle digest mismatch")


def preflight(forge, dist, approvals, env):
    data = run(["node", str(forge / "scripts/public-artifact-preflight.mjs"),
                str(dist), str(approvals)], forge, env, "pinned Forge preflight", capture=True)
    report = json.loads(data)
    require(report.get("passed") is True and
            re.fullmatch(r"[0-9a-f]{64}", str(report.get("inventorySha256", ""))),
            "Forge preflight rejected")
    return data


def browser_check(source, env):
    # Use the exact rebuilt bytes already bound to the candidate. Loopback only.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = "http://127.0.0.1:" + str(port)
    proc = subprocess.Popen(["npm", "run", "preview", "--", "--host", "127.0.0.1",
                             "--port", str(port), "--strictPort"], cwd=source, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(30):
            require(proc.poll() is None, "preview exited before acceptance")
            try:
                with urllib.request.urlopen(base + "/release-marker.json", timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(1)
        else:
            raise Rejected("preview readiness timed out")
        run([sys.executable, str(source / "scripts/check-cortex-release-browser.py"), base],
            source, env, "real browser acceptance", timeout=600)
    finally:
        stop_group(proc)


def execute(subject, source_mirror, forge_mirror, bundle, npm_cache, browser_cache, gitleaks):
    subject_ok(subject)
    require(os.geteuid() != 0, "verifier must use a dedicated non-root account")
    bundle = regular_directory(bundle)
    npm_cache = regular_directory(npm_cache)
    browser_cache = regular_directory(browser_cache)
    require(importlib.metadata.version("playwright") == "1.63.0", "Playwright 1.63.0 required")
    require(gitleaks.is_absolute() and gitleaks.is_file() and not gitleaks.is_symlink(),
            "gitleaks must be a pre-provisioned absolute regular executable")
    with tempfile.TemporaryDirectory(prefix="cortex-independent-") as temp:
        root = Path(temp)
        env = environment(root)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_cache)
        checks = {}
        check_bundle(bundle, subject, env)
        require(run(["node", "--version"], root, env, "Node version", capture=True)
                .decode().strip().startswith("v22."), "Node 22 required")
        require(run([str(gitleaks), "version"], root, env, "scanner version", capture=True)
                .decode().strip().lstrip("v") == "8.30.1", "gitleaks 8.30.1 required")
        source = clean_source(source_mirror, root / "source.git", subject["sha"], root, env, "Cortex")
        forge = clean_source(forge_mirror, root / "forge.git", FORGE_PIN, root, env, "Forge")
        checks["source_binding"] = True
        # Full mirror refs; no scanner output/secret values in report.
        run([str(gitleaks), "git", "--redact=100", "--no-banner", "--log-level", "warn",
             "--exit-code", "10", "--log-opts=--all", str(root / "source.git")],
            root, env, "full-history secret scan", timeout=600)
        checks["secret_scan"] = True
        lock = source / "package-lock.json"
        require(lock.is_file() and not lock.is_symlink(), "missing dependency lock")
        lock_hash = hashlib.sha256(lock.read_bytes()).hexdigest()
        run(["npm", "ci", "--ignore-scripts", "--offline", "--cache", str(npm_cache)],
            source, env, "locked offline dependency install", timeout=600)
        require(hashlib.sha256(lock.read_bytes()).hexdigest() == lock_hash, "lock mutated")
        checks["dependency_lock"] = True
        tests = sorted((source / "tests").glob("*.test.mjs"))
        require(bool(tests), "no regression test files")
        run(["node", "--test", *map(str, tests)], source, env, "Cortex regressions", timeout=600)
        for command in ("lint", "typecheck", "build"):
            run(["npm", "run", command], source, env, "Cortex " + command, timeout=600)
        checks["tests"] = True
        dist = source / "dist"
        marker = dist / "release-marker.json"
        require(not marker.exists() and not marker.is_symlink(), "unexpected pre-existing marker")
        marker.write_text(json.dumps({"commit": subject["sha"], "repository": REPO},
                                     separators=(",", ":")) + "\n", encoding="utf-8")
        approvals = source / "cortex/release/public-assets.json"
        report = preflight(forge, dist, approvals, env)
        rebuilt = root / "rebuilt"
        rebuilt.mkdir()
        shutil.copytree(dist, rebuilt / "dist", symlinks=True)
        (rebuilt / "preflight.json").write_bytes(report)
        (rebuilt / "commit.txt").write_text(subject["sha"] + "\n", encoding="utf-8")
        check_bundle(rebuilt, subject, env)
        checks["bundle_digest"] = True
        browser_check(source, env)
        checks["browser_acceptance"] = True
        # Recheck both copies and lock after tests/browser to catch mutations.
        check_bundle(bundle, subject, env)
        check_bundle(rebuilt, subject, env)
        require(preflight(forge, dist, approvals, env) == report, "browser-tested dist changed")
        require(hashlib.sha256(lock.read_bytes()).hexdigest() == lock_hash, "lock changed")
        require(set(checks) == CHECKS and all(checks.values()), "incomplete checks")
        return {"schema": "aift.cortex.unsigned-verifier-report.v1", "subject": subject,
                "outcome": "UNSIGNED_CHECKS_PASSED", "checks": checks,
                "dependency_lock_sha256": lock_hash, "completed_at": int(time.time()),
                "forge_pin": FORGE_PIN, "release_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subject", type=Path, required=True)
    parser.add_argument("--source-mirror", type=Path, required=True)
    parser.add_argument("--forge-mirror", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--npm-cache", type=Path, required=True)
    parser.add_argument("--browser-cache", type=Path, required=True)
    parser.add_argument("--gitleaks", type=Path, required=True)
    parser.add_argument("--isolated-verifier", action="store_true",
                        help="operator acknowledges disposable credential-free verifier boundary")
    args = parser.parse_args()
    try:
        require(args.isolated_verifier, "operator-isolated verifier is required")
        report = execute(read_subject(args.subject), args.source_mirror, args.forge_mirror,
                         args.bundle, args.npm_cache, args.browser_cache, args.gitleaks)
        print(json.dumps(report, sort_keys=True), flush=True)
        return 0
    except Rejected as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": str(exc),
                          "release_authorized": False}), flush=True)
        return 4
    except Exception as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": type(exc).__name__,
                          "release_authorized": False}), flush=True)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
