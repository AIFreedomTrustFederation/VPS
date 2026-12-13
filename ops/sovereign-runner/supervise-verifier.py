#!/usr/bin/env python3
"""Operator-side supervisor for credential-free Cortex verification.

This is intentionally NOT a signing endpoint. A successful captured report is
still untrusted workload output until independently commissioned and reviewed.
The supervisor does not load any private signing or publication material.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import selectors
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "verify-cortex.py"
MAX_REPORT = 65536
DEADLINE = 7200
REPO = "AIFreedomTrustFederation/c-848263"
FORGE_PIN = "300d3e7bfb6279de551f833cc699f3f8d129c376"
SUBJECT = {"repository", "ref", "sha", "bundle_id", "bundle_sha256"}
CHECKS = {"source_binding", "bundle_digest", "dependency_lock",
          "tests", "secret_scan", "browser_acceptance"}
REPORT = {"schema", "subject", "outcome", "checks", "dependency_lock_sha256",
          "completed_at", "forge_pin", "release_authorized"}
CLEAN_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}


class Rejected(Exception):
    pass


def require(value, message):
    if not value:
        raise Rejected(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def root_managed(path, directory=False):
    """Reject symlink ancestors and non-root-writable trust paths."""
    require(path.is_absolute() and ".." not in path.parts, "absolute trusted path required")
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        require(not stat.S_ISLNK(info.st_mode) and info.st_uid == 0
                and not info.st_mode & 0o022, "path is not root-managed")
        if item != path or directory:
            require(stat.S_ISDIR(info.st_mode), "expected directory")
        else:
            require(stat.S_ISREG(info.st_mode), "expected regular file")
    return path


def read_subject(path):
    root_managed(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT + 1)
    require(len(raw) <= MAX_REPORT, "subject exceeds limit")
    return subject_ok(json.loads(raw))


def subject_ok(subject):
    require(isinstance(subject, dict) and set(subject) == SUBJECT, "invalid subject fields")
    require(subject["repository"] == REPO and subject["ref"] == "refs/heads/main",
            "subject is outside Cortex main")
    sha, bid, digest = subject["sha"], subject["bundle_id"], subject["bundle_sha256"]
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha), "invalid source SHA")
    require(isinstance(bid, str) and re.fullmatch(sha + r"-[0-9]+-[0-9]+", bid),
            "invalid bundle ID")
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "invalid bundle digest")
    return subject


def validate_report(report, subject, started, finished):
    """Validate shape/binding only. Never grant a signature from this function."""
    require(isinstance(report, dict) and set(report) == REPORT, "invalid verifier report fields")
    require(report["schema"] == "aift.cortex.unsigned-verifier-report.v1"
            and report["outcome"] == "UNSIGNED_CHECKS_PASSED"
            and report["release_authorized"] is False, "unsigned checks did not pass")
    require(report["subject"] == subject and report["forge_pin"] == FORGE_PIN,
            "report does not bind the requested subject and verifier policy")
    checks = report["checks"]
    require(isinstance(checks, dict) and set(checks) == CHECKS
            and all(v is True for v in checks.values()), "missing or failed check")
    require(type(report["completed_at"]) is int
            and started <= report["completed_at"] <= finished, "report time outside execution")
    digest = report["dependency_lock_sha256"]
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "invalid lock digest")
    return report


def unit_command(args, account, unit):
    # The service manager parses ReadWritePaths as a list; fail closed rather
    # than accidentally granting writes to a different path. Requires v254+.
    cache = str(args.npm_cache)
    require(not any(c == chr(39) or c.isspace() or c in '"\\:%' for c in cache),
            "unsupported character in verifier cache path")
    # No shell, no caller-selected executable, no secret environment.
    return [
        "/usr/bin/systemd-run", "--quiet", "--pipe", "--wait", "--collect",
        "--expand-environment=no", "--unit", unit,
        "--property", f"User={account.pw_uid}",
        "--property", f"Group={account.pw_gid}",
        "--property", "NoNewPrivileges=yes",
        "--property", "ProtectSystem=strict",
        "--property", "ProtectHome=yes",
        "--property", "PrivateTmp=yes",
        "--property", "PrivateNetwork=yes",
        "--property", "PrivateDevices=yes",
        "--property", "ProtectKernelTunables=yes",
        "--property", "ProtectKernelModules=yes",
        "--property", "ProtectControlGroups=yes",
        "--property", "RestrictSUIDSGID=yes",
        "--property", "CapabilityBoundingSet=",
        "--property", "KillMode=control-group",
        "--property", "TimeoutStopSec=10s",
        "--property", f"RuntimeMaxSec={DEADLINE}s",
        "--property", "MemoryMax=8G",
        "--property", "TasksMax=512",
        "--property", "CPUQuota=200%",
        "--property", f"ReadWritePaths={args.npm_cache}",
        "--",
        "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8",
        str(args.python), "-I", "-B", str(RUNNER),
        "--subject", str(args.subject), "--source-mirror", str(args.source_mirror),
        "--forge-mirror", str(args.forge_mirror), "--bundle", str(args.bundle),
        "--npm-cache", str(args.npm_cache), "--browser-cache", str(args.browser_cache),
        "--gitleaks", str(args.gitleaks), "--isolated-verifier",
    ]


def stop(unit):
    try:
        result = subprocess.run(["/usr/bin/systemctl", "stop", unit + ".service"],
                                env=CLEAN_ENV, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30, check=False)
        require(result.returncode == 0, "unit termination unconfirmed; operator reconciliation required")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Rejected("unit termination unconfirmed; operator reconciliation required") from exc


def bounded_capture(command, timeout):
    """Bound the captured byte count and wall clock, including a stuck output pipe."""
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(command, env=CLEAN_ENV, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise Rejected("supervisor output deadline exceeded")
                chunk = os.read(proc.stdout.fileno(), min(8192, MAX_REPORT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                require(len(data) <= MAX_REPORT, "captured verifier report exceeds limit")
        rc = proc.wait(timeout=max(0.01, deadline - time.monotonic()))
        return rc, bytes(data)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stdout.close()


def execute(args):
    require(os.geteuid() == 0, "supervisor requires authorized root operator")
    require(args.commissioned_boundary, "operator must acknowledge commissioned test boundary")
    account = pwd.getpwnam(args.verifier_user)
    require(account.pw_uid >= 1000 and account.pw_gid != 0, "dedicated non-root account required")
    for path in (RUNNER, HERE / "cortex-bundle-digest.sh", args.python, args.gitleaks):
        root_managed(path)
    for path in (args.source_mirror, args.forge_mirror, args.bundle, args.browser_cache):
        root_managed(path, directory=True)
    # Dedicated writable npm cache is the sole explicit writable host mount.
    cache = args.npm_cache
    root_managed(cache.parent, directory=True)
    meta = cache.lstat()
    require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == account.pw_uid
            and not meta.st_mode & 0o077, "npm cache must be private to verifier account")
    subject = read_subject(args.subject)
    unit = "aift-cortex-verifier-" + uuid.uuid4().hex
    command = unit_command(args, account, unit)
    started = int(time.time())
    try:
        rc, raw = bounded_capture(command, DEADLINE + 45)
    except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt, Rejected):
        stop(unit)
        raise Rejected("supervised execution interrupted or output rejected")
    require(rc == 0, "supervised verifier exited nonzero")
    finished = int(time.time())
    report = validate_report(json.loads(raw), subject, started, finished)
    # A same-UID build may still forge its verifier parent's stdout. This
    # record deliberately makes no independent-attestation or signing claim.
    return {"schema": "aift.cortex.supervised-check-observation.v1",
            "unit": unit, "subject": subject, "started_at": started,
            "finished_at": finished, "exit_code": rc,
            "report_sha256": hashlib.sha256(canonical(report)).hexdigest(),
            "report": report, "signature_issued": False,
            "release_authorized": False,
            "outcome": "OBSERVED_UNSIGNED_REPORT"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("subject", "source-mirror", "forge-mirror", "bundle", "npm-cache",
                 "browser-cache", "gitleaks", "python"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--verifier-user", required=True)
    parser.add_argument("--commissioned-boundary", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(execute(args), sort_keys=True))
        return 0
    except Rejected as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": str(exc),
                          "signature_issued": False, "release_authorized": False}))
        return 4
    except Exception as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": type(exc).__name__,
                          "signature_issued": False, "release_authorized": False}))
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
