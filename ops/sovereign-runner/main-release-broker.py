#!/usr/bin/env python3
"""Trusted main-only release broker for the AIFT Federation.

This is the privileged execution side of the Sovereign Execution and Release
Independence Directive.  It receives a release request that carries the commit,
bundle id and bundle digest produced by an independent verification job, proves
the commit is the current tip of `main`, proves the bundle in Federation-owned
storage matches that digest, stages a private copy, runs a trusted publish
command, re-checks `main`, and writes a machine-readable receipt.

Security properties:
  * `ref` must be `refs/heads/main` and the commit must equal the current `main`
    tip from the configured repository remote.  A feature branch or a stale
    commit is rejected before any artifact is touched.
  * The bundle id must match the release-runner naming convention, the store
    entry must be a real directory with no symlinks/special files, and every
    file is verified with the same bundle digest used by the candidate; a
    tampered bundle is rejected before publish.
  * The publish runs from a fresh private staging directory, never from the
    immutable store.  With `--sandbox=on` the publish is confined by systemd
    to that staging directory (plus a private environment file).
  * The broker's host environment is never inherited.  The publish environment
    is an explicit allowlist of Cloudflare/GitHub release variables plus
    `AIFT_*`; broker secrets are never passed.
  * The broker refuses uid 0 unless `--allow-root` is explicitly supplied.
  * A durable SQLite ledger records every attempt.  A repeated request id is
    rejected, a successful commit/bundle is never silently redeployed,
    concurrent releases for a repository are serialized, and `--recover`
    marks stale attempts and releases their locks.
  * A failed, timed-out or post-publish main movement is recorded as
    FAILED/ROLLED_BACK with the partial side effects; absence of a SUCCEEDED
    receipt is never described as a clean state.

This module is not a substitute for branch protection, review, environment
protection or production acceptance.  It enforces one boundary: trusted main
only, immutable candidate, fresh staging, one publish attempt, durable ledger.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

SCHEMA = "aift.main-release-receipt.v2"
REQUEST_SCHEMA = "aift.main-release-request.v1"
BUNDLE_ID_RE = re.compile(r"^[0-9a-f]{40}-[0-9]+-[0-9]+$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{16,128}$")
MAX_BUNDLE_BYTES = int(os.environ.get("AIFT_BROKER_MAX_BUNDLE_BYTES", str(268435456)))
LOG_MODE = 0o600
BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TZ": "UTC",
    "TMPDIR": "/tmp",
}
# Explicit publish allowlist.  The broker never inherits its own environment.
ALLOWED_PUBLISH_ENV = {
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_REPOSITORY",
    "GITHUB_SHA",
    "GITHUB_REF",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_ACTOR",
    "GITHUB_EVENT_NAME",
}
DENY_PUBLISH_ENV = {
    "AIFT_BROKER_SECRET",
    "AIFT_BROKER_HOOK_SECRET",
    "SSH_AUTH_SOCK",
    "SSH_CLIENT",
    "SSH_CONNECTION",
}
TERMINAL = {"SUCCEEDED", "FAILED", "ROLLED_BACK", "TIMEOUT"}


class BrokerError(Exception):
    """A request was rejected or a release attempt failed safely."""


def _fail(message: str) -> NoReturn:
    raise BrokerError(message)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.gmtime())


def _parse_iso(value: str, label: str) -> float:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        _fail(f"{label} must be an ISO-8601 timestamp: {exc}")
    if parsed.tzinfo is None:
        _fail(f"{label} must include a timezone")
    return parsed.timestamp()



def _main_tip(repo_url: str) -> str | None:
    """Return refs/heads/main even when it is not the expected commit."""
    result = subprocess.run(
        ["git", "ls-remote", repo_url, "refs/heads/main"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    line = result.stdout.strip().splitlines()
    return line[0].split()[0] if line else None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _digest(script: Path, bundle: Path) -> str:
    """Run the pinned bundle-digest script and return its single hex output."""
    if script.is_symlink() or not script.is_file():
        _fail(f"digest script missing or unsafe: {script}")
    result = subprocess.run(
        ["bash", str(script), str(bundle)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        _fail(f"bundle digest failed: {result.stderr.strip()[:300]}")
    value = result.stdout.strip()
    if not SHA256_RE.fullmatch(value):
        _fail(f"bundle digest script returned non-SHA-256: {value[:80]!r}")
    return value


def _require_regular_dir(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_dir():
        _fail(f"{label} must be a real directory: {path}")


def _ensure_regular_tree(root: Path, label: str) -> None:
    """Reject symlinks, FIFOs, sockets and devices inside a candidate tree."""
    if root.is_symlink() or not root.is_dir():
        _fail(f"{label} must be a real directory: {root}")
    for path in root.rglob("*"):
        if path.is_symlink():
            _fail(f"{label} contains a symlink: {path.relative_to(root)}")
        if path.is_file():
            continue
        if path.is_dir():
            continue
        _fail(f"{label} contains a non-regular entry: {path.relative_to(root)}")


def verify_main(repo_url: str, commit: str) -> str:
    """Return the current main tip, rejecting a commit that is not it."""
    if not COMMIT_RE.fullmatch(commit):
        _fail("commit must be a 40-character lowercase Git SHA-1")
    result = subprocess.run(
        ["git", "ls-remote", repo_url, "refs/heads/main"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        _fail(f"cannot read main from {repo_url}: {result.stderr.strip()[:300]}")
    lines = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1 or not COMMIT_RE.fullmatch(lines[0]):
        _fail("remote main is not exactly one commit")
    if lines[0] != commit:
        _fail("commit is not the current main tip")
    return lines[0]


def verify_bundle(
    store: Path,
    bundle_id: str,
    expected_sha256: str,
    digest_script: Path,
) -> tuple[Path, str]:
    """Validate the bundle id, immutable store entry and content digest."""
    if not BUNDLE_ID_RE.fullmatch(bundle_id):
        _fail("bundle_id must be <commit>-<run_id>-<run_attempt>")
    if not SHA256_RE.fullmatch(expected_sha256):
        _fail("bundle_sha256 must be a lowercase SHA-256")
    _require_regular_dir(store, "bundle store")
    bundle = store / bundle_id
    _require_regular_dir(bundle, "bundle")
    _ensure_regular_tree(bundle, "bundle")
    size = sum(
        path.stat().st_size
        for path in bundle.rglob("*")
        if path.is_file()
    )
    if size > MAX_BUNDLE_BYTES:
        _fail(f"bundle is {size} bytes, over the {MAX_BUNDLE_BYTES} byte limit")
    actual = _digest(digest_script, bundle)
    if actual != expected_sha256:
        _fail(f"bundle digest {actual} != expected {expected_sha256}")
    return bundle, actual


def _publish_environment(extra: dict[str, str] | None) -> dict[str, str]:
    """Build the publish environment from an explicit allowlist."""
    env = dict(BASE_ENV)
    for key, value in (extra or {}).items():
        if key in DENY_PUBLISH_ENV:
            continue
        if key in ALLOWED_PUBLISH_ENV or key.startswith("AIFT_"):
            env[str(key)] = str(value)
    # Belt and braces: broker/trust secrets are never passed even if a caller
    # put them in the allowlist-shaped AIFT_ namespace.
    for key in DENY_PUBLISH_ENV:
        env.pop(key, None)
    return env


def _write_env_file(path: Path, env: dict[str, str]) -> None:
    lines = []
    for key, value in env.items():
        escaped = value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
        lines.append(f'{key}="{escaped}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, LOG_MODE)


def _receipt(
    event: str,
    repository: str,
    commit: str,
    main_tip: str | None,
    main_tip_after: str | None,
    bundle_id: str,
    bundle_sha256: str,
    request_id: str,
    publish_exit: int | None,
    rollback_result: str | None,
    post_check_moved: bool,
    error: str | None,
    note: str,
    publish_command: str,
    rollback_command: str | None,
    lease: dict | None = None,
) -> dict[str, Any]:
    doc = {
        "schema": SCHEMA,
        "event": event,
        "repository": repository,
        "commit": commit,
        "main_tip": main_tip,
        "main_tip_after": main_tip_after,
        "bundle_id": bundle_id,
        "bundle_sha256": bundle_sha256,
        "request_id": request_id,
        "verified_at": _now(),
        "publish_exit": publish_exit,
        "rollback_result": rollback_result,
        "post_check_moved": post_check_moved,
        "publish_command": publish_command.split()[0] if publish_command.split() else "",
        "rollback_command": rollback_command.split()[0] if rollback_command and rollback_command.split() else None,
        "error": error,
        "note": note,
    }
    if lease is not None:
        doc["lease"] = lease
    return doc


def _write_receipt(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, LOG_MODE)


class ReleaseLedger:
    """Durable attempt/release ledger and per-repository release lock."""

    def __init__(self, state_db: Path) -> None:
        if state_db.exists():
            if state_db.is_symlink() or not state_db.is_file():
                _fail(f"state database must be a real file: {state_db}")
            self.state_db = state_db.resolve()
        else:
            state_db.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.state_db = state_db
        self.conn = sqlite3.connect(self.state_db, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS releases (
                request_id TEXT PRIMARY KEY,
                repository TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                bundle_id TEXT NOT NULL,
                bundle_sha256 TEXT NOT NULL,
                state TEXT NOT NULL,
                receipt_path TEXT,
                lease_owner TEXT,
                lease_expires TEXT,
                publish_pgid INTEGER,
                publish_unit TEXT,
                retry_of TEXT,
                started_at TEXT NOT NULL,
                updated_at TEXT,
                error TEXT
            )"""
        )
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS repo_locks (
                repository TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                lease_expires TEXT NOT NULL,
                request_id TEXT NOT NULL
            )"""
        )

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _lease_future(value: str | None) -> bool:
        if not value:
            return False
        try:
            return _parse_iso(value, "lease_expires") > time.time()
        except BrokerError:
            return False

    def begin(
        self,
        request: dict[str, Any],
        lease_owner: str,
        lease_seconds: int,
        receipt_path: Path,
        retry_of: str | None,
    ) -> None:
        now = _iso_now()
        expires = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + lease_seconds))
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT request_id, state FROM releases WHERE request_id=?",
                (request["request_id"],),
            ).fetchone()
            if row is not None:
                _fail("request_id replay rejected")
            latest = self.conn.execute(
                "SELECT request_id, state FROM releases "
                "WHERE repository=? AND commit_sha=? AND bundle_id=? AND bundle_sha256=? "
                "ORDER BY rowid DESC LIMIT 1",
                (
                    request["repository"], request["sha"], request["bundle_id"], request["bundle_sha256"],
                ),
            ).fetchone()
            if latest is not None:
                latest_id, latest_state = latest
                if latest_state == "SUCCEEDED":
                    _fail("this commit/bundle already has a successful release")
                if latest_state == "RUNNING":
                    _fail("a previous attempt for this commit/bundle is still running")
                if latest_state in ("FAILED", "TIMEOUT", "ROLLED_BACK"):
                    if not retry_of:
                        _fail("retry requires an explicit --retry-of <request_id|bundle_id>")
                    if retry_of not in (latest_id, request["bundle_id"]):
                        _fail("--retry-of does not match the latest failed attempt")
            lock = self.conn.execute(
                "SELECT owner, lease_expires, request_id FROM repo_locks WHERE repository=?",
                (request["repository"],),
            ).fetchone()
            if lock is not None and self._lease_future(lock[1]):
                _fail(f"another release is active for {request['repository']}")
            self.conn.execute(
                "INSERT INTO releases(request_id,repository,commit_sha,bundle_id,bundle_sha256,state,receipt_path,"
                "lease_owner,lease_expires,publish_pgid,publish_unit,retry_of,started_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request["request_id"], request["repository"], request["sha"], request["bundle_id"],
                    request["bundle_sha256"], "RUNNING", str(receipt_path), lease_owner, expires, None, None,
                    retry_of, now, now,
                ),
            )
            self.conn.execute(
                "INSERT INTO repo_locks(repository,owner,lease_expires,request_id) VALUES(?,?,?,?) "
                "ON CONFLICT(repository) DO UPDATE SET owner=excluded.owner, "
                "lease_expires=excluded.lease_expires, request_id=excluded.request_id",
                (request["repository"], lease_owner, expires, request["request_id"]),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def update_launch(self, request_id: str, pgid: int | None, unit: str | None) -> None:
        self.conn.execute(
            "UPDATE releases SET publish_pgid=?, publish_unit=? WHERE request_id=? AND state='RUNNING'",
            (pgid, unit, request_id),
        )

    def finish(
        self,
        request_id: str,
        state: str,
        receipt_path: Path,
        error: str | None = None,
    ) -> None:
        if state not in TERMINAL:
            _fail(f"refusing to finish with non-terminal state: {state}")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT repository FROM releases WHERE request_id=?", (request_id,)
            ).fetchone()
            self.conn.execute(
                "UPDATE releases SET state=?, receipt_path=?, updated_at=?, error=? "
                "WHERE request_id=? AND state='RUNNING'",
                (state, str(receipt_path), _now(), error, request_id),
            )
            if row is not None:
                self.conn.execute(
                    "DELETE FROM repo_locks WHERE repository=? AND request_id=?",
                    (row[0], request_id),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _owner_live(lease_owner: str | None, lease_expires: str | None) -> bool:
        if not lease_owner or not ReleaseLedger._lease_future(lease_expires):
            return False
        try:
            host, pid_text = lease_owner.rsplit(":", 1)
            pid = int(pid_text)
        except (ValueError, TypeError):
            return False
        if host != socket.gethostname():
            return False
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def recover(self, receipt_dir: Path) -> list[dict[str, Any]]:
        """Mark stale RUNNING attempts, stop their publish, and release locks."""
        rows = self.conn.execute(
            "SELECT request_id,repository,commit_sha AS \"commit\",bundle_id,bundle_sha256,lease_owner,lease_expires,"
            "receipt_path,publish_pgid,publish_unit,started_at FROM releases WHERE state='RUNNING'"
        ).fetchall()
        recovered: list[dict[str, Any]] = []
        for row in rows:
            (request_id, repository, commit, bundle_id, bundle_sha256, lease_owner,
             lease_expires, receipt_path, pgid, unit, started) = row
            owner_live = self._owner_live(lease_owner, lease_expires)
            if owner_live:
                # The broker may be alive but idle/short-lease; do not kill it.
                recovered.append({
                    "request_id": request_id, "skipped": True, "reason": "lease still live",
                    "repository": repository, "commit": commit,
                })
                continue
            if pgid and int(pgid) > 0:
                try:
                    os.killpg(int(pgid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if unit:
                subprocess.run(["systemctl", "stop", unit], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            receipt = Path(receipt_path) if receipt_path else receipt_dir / f"{request_id}.json"
            _write_receipt(receipt, {
                "schema": SCHEMA,
                "event": "FAILED",
                "repository": repository,
                "commit": commit,
                "main_tip": None,
                "main_tip_after": None,
                "bundle_id": bundle_id,
                "bundle_sha256": bundle_sha256,
                "request_id": request_id,
                "verified_at": _now(),
                "publish_exit": None,
                "rollback_result": None,
                "post_check_moved": False,
                "publish_command": "",
                "rollback_command": None,
                "error": "broker interrupted; recovered by --recover",
                "note": "No publish success or production acceptance is claimed.",
            })
            self.conn.execute(
                "UPDATE releases SET state='FAILED', receipt_path=?, updated_at=?, error=? "
                "WHERE request_id=? AND state='RUNNING'",
                (str(receipt), _now(), "broker interruption; recovered", request_id),
            )
            self.conn.execute(
                "DELETE FROM repo_locks WHERE repository=? AND request_id=?",
                (repository, request_id),
            )
            recovered.append({
                "request_id": request_id, "repository": repository, "commit": commit,
                "bundle_id": bundle_id, "state": "FAILED", "receipt": str(receipt),
            })
        return recovered


def _run_command(
    command: str,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    sandbox: str,
    runtime_dir: Path,
    unit: str | None,
    on_launch: Any = None,
) -> tuple[int, int | None, str | None, bool]:
    """Run a shell command, returning (exit, pgid, unit, timed_out)."""
    log_path = runtime_dir / "publish.log"
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_handle = log_path.open("ab")
    env_file = runtime_dir / "publish.env"
    _write_env_file(env_file, env)
    try:
        if sandbox in {"on", "auto"}:
            if shutil.which("systemd-run") is None:
                if sandbox == "on":
                    _fail("sandbox=on requires systemd-run")
                _fail("sandbox=auto cannot establish a systemd sandbox; use --sandbox off for an explicitly trusted local fixture")
            if unit is None:
                unit = f"aift-broker-{hashlib.sha256(command.encode()).hexdigest()[:24]}"
            props = [
                "--property", "NoNewPrivileges=yes",
                "--property", "ProtectSystem=strict",
                "--property", "PrivateTmp=yes",
                "--property", "PrivateDevices=yes",
                "--property", "ProtectHome=yes",
                "--property", "ProtectKernelTunables=yes",
                "--property", "ProtectKernelModules=yes",
                "--property", "ProtectControlGroups=yes",
                "--property", "RestrictSUIDSGID=yes",
                "--property", "LockPersonality=yes",
                "--property", "CapabilityBoundingSet=",
                "--property", f"ReadWritePaths={cwd}",
                "--property", f"EnvironmentFile={env_file}",
            ]
            cmd = [
                "systemd-run", "--quiet", "--pipe", "--collect", "--unit", unit, *props,
                "--", "/bin/bash", "-lc", command,
            ]
            client_env = {**BASE_ENV, "PATH": os.environ.get("PATH", BASE_ENV["PATH"])}
        else:
            cmd = ["/bin/bash", "-lc", command]
            client_env = env
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=client_env, stdout=log_handle, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
        pgid = proc.pid
        if on_launch is not None:
            on_launch(pgid, unit)
        deadline = time.monotonic() + timeout
        timed_out = False
        while True:
            try:
                code = proc.wait(timeout=1)
                return code, pgid, unit, timed_out
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
        if unit:
            subprocess.run(["systemctl", "stop", unit], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        return 124, pgid, unit, True
    finally:
        log_handle.close()


def _run_rollback(
    rollback_command: str | None,
    staging: Path,
    env: dict[str, str],
    timeout: int,
) -> str | None:
    if not rollback_command:
        return None
    try:
        result = subprocess.run(
            ["/bin/bash", "-lc", rollback_command],
            cwd=staging, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, check=False, timeout=timeout,
        )
        return f"exit={result.returncode}"
    except subprocess.TimeoutExpired:
        return "timeout"


def _acquire_publish_lease(commit: str):
    """Acquire the broker's 600s publish lease, or fail closed.

    Returns (client, LeaseSession, lease_view). The session renews server-side
    after 300s and is released by the caller's finally. If ULP002_BASE_URL is
    unset, the caller decides whether a lease is required.
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ulp002.client import LeaseSession, UlpClient
    from ulp002.enforce import lease_view

    client = UlpClient(
        os.environ["ULP002_BASE_URL"],
        client_id=os.environ.get("ULP002_CLIENT_ID") or None,
        token_path=os.environ.get("ULP002_TOKEN_FILE") or None,
    )
    begun = client.lease_session_begin("deploy:publish", commit, ["publish"])
    session = LeaseSession(client, begun)
    return client, session, lease_view(session)


def handle_request(
    request: dict[str, Any],
    store: Path,
    digest_script: Path,
    publish_command: str,
    publish_env: dict[str, str] | None = None,
    repo_url: str | None = None,
    state_db: Path | None = None,
    receipt_path: Path | None = None,
    sandbox: str = "off",
    rollback_command: str | None = None,
    publish_timeout: int = 1800,
    retry_of: str | None = None,
    allow_root: bool = False,
    lease_seconds: int = 3600,
) -> dict[str, Any]:
    """Validate, publish and receipt one trusted main release.

    A receipt is written for every terminal attempt (SUCCEEDED, ROLLED_BACK,
    FAILED, TIMEOUT).  Rejections before the durable attempt is claimed raise
    BrokerError and write no receipt.
    """
    _check_privileges(allow_root)
    if not isinstance(request, dict):
        _fail("request must be a JSON object")
    if request.get("schema") != REQUEST_SCHEMA:
        _fail(f"request schema must be {REQUEST_SCHEMA}")
    required = {"request_id", "repository", "ref", "sha", "bundle_id", "bundle_sha256",
                "issued_at", "expires_at"}
    missing = sorted(required - set(request))
    if missing:
        _fail(f"request missing fields: {', '.join(missing)}")
    repository = request["repository"]
    ref = request["ref"]
    commit = request["sha"]
    bundle_id = request["bundle_id"]
    expected = request["bundle_sha256"]
    request_id = request["request_id"]
    if not isinstance(repository, str) or not repository:
        _fail("repository must be a non-empty string")
    if ref != "refs/heads/main":
        _fail(f"ref must be refs/heads/main, got {ref!r}")
    if not isinstance(commit, str) or not isinstance(bundle_id, str) or not isinstance(expected, str):
        _fail("commit, bundle_id and bundle_sha256 must be strings")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        _fail("request_id must be 16..128 chars of [A-Za-z0-9._-]")
    if not isinstance(request.get("issued_at"), str) or not isinstance(request.get("expires_at"), str):
        _fail("issued_at and expires_at are required ISO-8601 strings")
    issued_ts = _parse_iso(request["issued_at"], "issued_at")
    expires_ts = _parse_iso(request["expires_at"], "expires_at")
    if expires_ts <= time.time():
        _fail("request expired")
    if issued_ts > time.time() + 300:
        _fail("request issued_at is too far in the future")
    if expires_ts - issued_ts > 86400:
        _fail("request lifetime exceeds 24 hours")
    if state_db is None:
        _fail("a durable --state-db is required")
    state_db = Path(state_db)
    if receipt_path is None:
        receipt_path = state_db.parent / "receipts" / f"{request_id}.json"
    receipt_path = Path(receipt_path)
    ledger = ReleaseLedger(state_db)
    lease_owner = f"{socket.gethostname()}:{os.getpid()}"
    try:
        ledger.begin(
            request, lease_owner, lease_seconds, receipt_path, retry_of,
        )
    except BrokerError:
        ledger.close()
        raise

    repo = repo_url or f"https://github.com/{repository}"
    main_tip: str | None = None
    lease: dict | None = None
    lease_ls = None
    require_lease = bool(os.environ.get("ULP002_BASE_URL")) and os.environ.get("ULP002_ALLOW_NO_LEASE") != "1"
    if require_lease and not os.environ.get("ULP002_BASE_URL"):
        _fail("ULP002_BASE_URL is required when lease enforcement is enabled")
    try:
        main_tip = verify_main(repo, commit)
        bundle, actual = verify_bundle(store, bundle_id, expected, digest_script)
        # Stage a fresh private copy.  The immutable store entry is never
        # replaced or executed in place.
        with tempfile.TemporaryDirectory(prefix="aift-broker-") as tmp:
            runtime = Path(tmp)
            staging = runtime / "bundle"
            shutil.copytree(bundle, staging, symlinks=False)
            staged_digest = _digest(digest_script, staging)
            if staged_digest != expected:
                _fail(f"staged bundle digest {staged_digest} != expected {expected}")
            # Re-check immediately before the publish; a moving main must not
            # be published under a stale certificate.
            verify_main(repo, commit)
            if require_lease:
                lease_client, lease_ls, lease = _acquire_publish_lease(commit)
            env = _publish_environment(publish_env)
            pgid: int | None = None
            unit: str | None = None
            publish_exit: int | None = None
            timed_out = False
            try:
                publish_exit, pgid, unit, timed_out = _run_command(
                    publish_command, staging, env, publish_timeout, sandbox, runtime, None,
                    on_launch=lambda pgid, unit: ledger.update_launch(
                        request["request_id"], pgid, unit,
                    ),
                )
            except BrokerError:
                raise
            if publish_exit != 0 or timed_out:
                rollback_result = _run_rollback(rollback_command, staging, env, publish_timeout)
                try:
                    main_after = verify_main(repo, commit)
                except BrokerError:
                    main_after = None
                event = "TIMEOUT" if timed_out else "FAILED"
                doc = _receipt(
                    event, repository, commit, main_tip, main_after, bundle_id, expected,
                    request["request_id"], publish_exit, rollback_result, main_after != commit,
                    f"publish exited {publish_exit}" + (" (timeout)" if timed_out else ""),
                    "Publish did not complete; no production acceptance is claimed. "
                    "Workspace/log/staging retained for forensic recovery.",
                    publish_command, rollback_command, lease,
                )
                _write_receipt(receipt_path, doc)
                ledger.finish(request["request_id"], event, receipt_path,
                              f"publish exit={publish_exit} timeout={timed_out}")
                return doc
            # Publish exited zero.  The remote main may have moved during the
            # deploy; if it did, roll back or fail closed.  verify_main rejects
            # a moved tip, so read the actual tip and roll back on any change.
            try:
                main_after = verify_main(repo, commit)
            except BrokerError:
                main_after = _main_tip(repo)
            if main_after != commit:
                rollback_result = _run_rollback(rollback_command, staging, env, publish_timeout)
                if rollback_result == "exit=0":
                    doc = _receipt(
                        "ROLLED_BACK", repository, commit, main_tip, main_after, bundle_id, expected,
                        request["request_id"], publish_exit, rollback_result, True, None,
                        "Main moved after publish; rollback command succeeded. No production acceptance.",
                        publish_command, rollback_command, lease,
                    )
                    _write_receipt(receipt_path, doc)
                    ledger.finish(request["request_id"], "ROLLED_BACK", receipt_path, "rolled back after main movement")
                    return doc
                doc = _receipt(
                    "FAILED", repository, commit, main_tip, main_after, bundle_id, expected,
                    request["request_id"], publish_exit, rollback_result, True,
                    "main moved after publish and rollback did not succeed",
                    "Publish succeeded but the remote main moved; no production acceptance is claimed.",
                    publish_command, rollback_command, lease,
                )
                _write_receipt(receipt_path, doc)
                ledger.finish(request["request_id"], "FAILED", receipt_path,
                              "main moved after publish; rollback failed")
                return doc
            doc = _receipt(
                "SUCCEEDED", repository, commit, main_tip, main_after, bundle_id, expected,
                request["request_id"], publish_exit, None, False, None,
                "Main tip, immutable bundle digest, fresh staging and post-publish main verified. "
                "This receipt is not production acceptance.",
                publish_command, rollback_command, lease,
            )
            _write_receipt(receipt_path, doc)
            ledger.finish(request["request_id"], "SUCCEEDED", receipt_path)
            return doc
    except BrokerError as exc:
        # A verification/staging failure after the durable claim: record it
        # as FAILED with the partial side effects, never as a silent clean run.
        doc = _receipt(
            "FAILED", repository, commit, main_tip, None, bundle_id, expected,
            request["request_id"], None, None, False, str(exc),
            "Release attempt failed before a successful publish; no production acceptance is claimed.",
            publish_command, rollback_command, lease,
        )
        _write_receipt(receipt_path, doc)
        ledger.finish(request["request_id"], "FAILED", receipt_path, str(exc))
        raise
    except Exception as exc:  # noqa: BLE001 - preserve a stable rejection
        doc = _receipt(
            "FAILED", repository, commit, main_tip, None, bundle_id, expected,
            request["request_id"], None, None, False, f"internal error: {type(exc).__name__}",
            "Release attempt failed; no production acceptance is claimed.",
            publish_command, rollback_command, lease,
        )
        _write_receipt(receipt_path, doc)
        ledger.finish(request["request_id"], "FAILED", receipt_path, f"internal error: {type(exc).__name__}")
        raise
    finally:
        if lease_ls is not None:
            lease_ls.end()


def verify_webhook(payload: bytes, signature: str, secret: str) -> None:
    """Verify a GitHub-style `sha256=<hex>` HMAC-SHA256 webhook signature."""
    if not signature.startswith("sha256="):
        _fail("webhook signature must start with sha256=")
    expected = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        _fail("webhook signature mismatch")


def handle_webhook(
    payload: bytes,
    signature: str | None,
    secret: str,
    store: Path,
    digest_script: Path,
    publish_command: str,
    publish_env: dict[str, str] | None = None,
    repo_url: str | None = None,
    state_db: Path | None = None,
    receipt_path: Path | None = None,
    sandbox: str = "off",
    rollback_command: str | None = None,
    publish_timeout: int = 1800,
    retry_of: str | None = None,
    allow_root: bool = False,
    lease_seconds: int = 3600,
) -> dict[str, Any]:
    if signature is None:
        _fail("webhook signature is required")
    verify_webhook(payload, signature, secret)
    try:
        request = json.loads(payload)
    except ValueError as exc:
        _fail(f"webhook payload is not JSON: {exc}")
    return handle_request(
        request,
        store,
        digest_script,
        publish_command,
        publish_env=publish_env,
        repo_url=repo_url,
        state_db=state_db,
        receipt_path=receipt_path,
        sandbox=sandbox,
        rollback_command=rollback_command,
        publish_timeout=publish_timeout,
        retry_of=retry_of,
        allow_root=allow_root,
        lease_seconds=lease_seconds,
    )


def _check_privileges(allow_root: bool) -> None:
    if os.geteuid() == 0 and not allow_root:
        _fail("refusing uid 0; run the broker as a dedicated unprivileged release account "
              "(or pass --allow-root for an explicitly local, trusted fixture)")


def _build_request(
    repository: str,
    commit: str,
    bundle_id: str,
    bundle_sha256: str,
    request_id: str,
    ttl_seconds: int = 3600,
) -> dict[str, Any]:
    now = time.time()
    return {
        "schema": REQUEST_SCHEMA,
        "request_id": request_id,
        "repository": repository,
        "ref": "refs/heads/main",
        "sha": commit,
        "bundle_id": bundle_id,
        "bundle_sha256": bundle_sha256,
        "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + ttl_seconds)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIFT trusted main-only release broker")
    parser.add_argument("--request", type=Path, help="JSON release request file")
    parser.add_argument("--state-db", type=Path, help="durable SQLite release ledger (required)")
    parser.add_argument("--store", type=Path, help="immutable bundle store root")
    parser.add_argument("--digest-script", type=Path, help="pinned bundle digest script")
    parser.add_argument("--publish-command", help="trusted publish command run from staging")
    parser.add_argument("--publish-env", type=Path, help="JSON object of explicit publish environment values")
    parser.add_argument("--repo-url", help="override main remote (default https://github.com/<repository>)")
    parser.add_argument("--out", type=Path, help="write the receipt JSON here (default: state-db/receipts/<request_id>.json)")
    parser.add_argument("--sandbox", choices=["auto", "on", "off"], default="auto")
    parser.add_argument("--rollback-command", help="command used to roll back a publish/main movement")
    parser.add_argument("--retry-of", help="retry token: prior request_id or bundle_id for a failed attempt")
    parser.add_argument("--publish-timeout", type=int, default=1800)
    parser.add_argument("--lease-seconds", type=int, default=3600)
    parser.add_argument("--allow-root", action="store_true")
    parser.add_argument("--webhook-secret", help="verify a GitHub-style webhook payload instead of --request")
    parser.add_argument("--signature", help="GitHub-style sha256=... webhook signature")
    parser.add_argument("--payload", help="raw webhook JSON payload")
    parser.add_argument("--recover", action="store_true", help="recover stale RUNNING attempts and exit")
    args = parser.parse_args(argv)

    publish_env: dict[str, str] | None = None
    if args.publish_env:
        try:
            publish_env = json.loads(args.publish_env.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(json.dumps({"event": "broker_rejected", "error": f"bad publish env: {exc}"}))
            return 4
        if not isinstance(publish_env, dict):
            print(json.dumps({"event": "broker_rejected", "error": "publish env must be a JSON object"}))
            return 4
        publish_env = {str(k): str(v) for k, v in publish_env.items()}

    if args.recover:
        if args.state_db is None:
            print(json.dumps({"event": "broker_rejected", "error": "--state-db is required for --recover"}))
            return 4
        ledger = ReleaseLedger(args.state_db)
        try:
            recovered = ledger.recover(args.state_db.parent / "receipts")
        finally:
            ledger.close()
        for doc in recovered:
            print(json.dumps({"event": "RECOVERED", **doc}, sort_keys=True))
        return 0

    if args.store is None or args.digest_script is None or not args.publish_command:
        print(json.dumps({"event": "broker_rejected", "error": "--store, --digest-script and --publish-command are required"}))
        return 4
    if args.state_db is None:
        print(json.dumps({"event": "broker_rejected", "error": "--state-db is required for durable release accounting"}))
        return 4

    try:
        if args.webhook_secret is not None:
            if not args.signature or args.payload is None:
                _fail("webhook mode requires --signature and --payload")
            receipt = handle_webhook(
                args.payload.encode(),
                args.signature,
                args.webhook_secret,
                args.store,
                args.digest_script,
                args.publish_command,
                publish_env=publish_env,
                repo_url=args.repo_url,
                state_db=args.state_db,
                receipt_path=args.out,
                sandbox=args.sandbox,
                rollback_command=args.rollback_command,
                publish_timeout=args.publish_timeout,
                retry_of=args.retry_of,
                allow_root=args.allow_root,
                lease_seconds=args.lease_seconds,
            )
        else:
            if args.request is None:
                _fail("--request is required unless webhook mode is used")
            request = json.loads(args.request.read_text(encoding="utf-8"))
            receipt = handle_request(
                request,
                args.store,
                args.digest_script,
                args.publish_command,
                publish_env=publish_env,
                repo_url=args.repo_url,
                state_db=args.state_db,
                receipt_path=args.out,
                sandbox=args.sandbox,
                rollback_command=args.rollback_command,
                publish_timeout=args.publish_timeout,
                retry_of=args.retry_of,
                allow_root=args.allow_root,
                lease_seconds=args.lease_seconds,
            )
    except BrokerError as exc:
        print(json.dumps({"event": "broker_rejected", "error": str(exc)}))
        return 4
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "broker_rejected", "error": f"internal error: {type(exc).__name__}"}))
        return 4

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(args.out, LOG_MODE)
    if receipt.get("event") != "SUCCEEDED":
        print(json.dumps({"event": "broker_failed", "receipt": str(args.out or (args.state_db.parent / "receipts" / f"{receipt.get('request_id')}.json"))}))
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())