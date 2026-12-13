#!/usr/bin/env python3
"""Trusted main-only release broker for the AIFT Federation.

This is the privileged execution side of the Sovereign Execution and Release
Independence Directive.  It receives a release request that carries the commit,
bundle id and bundle digest produced by an independent verification job, proves
the commit is the current tip of `main`, proves the bundle in Federation-owned
storage matches that digest, stages a private copy, runs a trusted publish
command, and writes a machine-readable receipt.

Security properties:
  * `ref` must be `refs/heads/main` and the commit must equal the current `main`
    tip from the configured repository remote.  A feature branch or a stale
    commit is rejected before any artifact is touched.
  * The bundle id must match the release-runner naming convention and the store
    path must not be a symlink.  Every file is verified with the same bundle
    digest used by the candidate; a tampered bundle is rejected before publish.
  * The publish runs from a fresh temporary staging directory, never from the
    immutable store, and the staging directory is removed on every exit path.
  * The broker never logs environment values, the full publish command line, or
    the bundle contents.  The receipt records the command name and digests only.
  * A failed or interrupted publish leaves a persistent reservation. Its external
    effect may be uncertain; reconcile through the existing rollback path before
    any operator-approved recovery. No success receipt is produced on failure.

This module is not a substitute for branch protection, review, environment
protection or production acceptance.  It enforces one boundary: trusted main
only, immutable candidate, fresh staging, one publish attempt.
"""
from __future__ import annotations

import argparse
import fcntl
import stat
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, NoReturn

SCHEMA = "aift.main-release-receipt.v1"
REPOSITORY = "AIFreedomTrustFederation/c-848263"
AUTH_DOMAIN = b"aift.cortex.release-authorization.v1\x00"
AUTH_FIELDS = frozenset({"repository", "ref", "sha", "bundle_id", "bundle_sha256",
                         "expires_at", "verification_receipt_sha256"})
MAX_AUTH_LIFETIME = 900
PUBLISH_ENV_KEYS = frozenset({"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
                              "CLOUDFLARE_PROJECT_NAME"})
BUNDLE_ID_RE = re.compile(r"^[0-9a-f]{40}-[0-9]+-[0-9]+$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_BUNDLE_BYTES = int(os.environ.get("AIFT_BROKER_MAX_BUNDLE_BYTES", str(268435456)))


class BrokerError(Exception):
    """A request was rejected; no publish was attempted."""


def _fail(message: str) -> NoReturn:
    raise BrokerError(message)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_private_key(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
            _fail("authorization key must be an owner-private regular file")
        key = stream.read(4097)
    if not 32 <= len(key) <= 4096:
        _fail("authorization key must contain 32..4096 bytes")
    return key


def verify_authorization(request: dict[str, Any], key: bytes) -> None:
    """Authenticate the exact release tuple and independent verifier receipt digest.

    This asserts a trusted issuer's approval, not that the receipt was actually
    produced by an independently commissioned verifier. That issuer is a separate
    deployment prerequisite. Never give its key to untrusted build jobs.
    """
    if set(request) != AUTH_FIELDS | {"authorization"}:
        _fail("unexpected or missing signed authorization fields")
    signature = request["authorization"]
    if not isinstance(signature, str) or not SHA256_RE.fullmatch(signature):
        _fail("invalid release authorization")
    fields = {k: request[k] for k in AUTH_FIELDS}
    expires = fields["expires_at"]
    now = int(time.time())
    if type(expires) is not int or not now < expires <= now + MAX_AUTH_LIFETIME:
        _fail("release authorization expired or exceeds lifetime")
    receipt = fields["verification_receipt_sha256"]
    if not isinstance(receipt, str) or not SHA256_RE.fullmatch(receipt):
        _fail("invalid verification receipt digest")
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    expected = hmac.new(key, AUTH_DOMAIN + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        _fail("release authorization signature mismatch")


@contextmanager
def _release_lock(state: Path):
    """One trusted local publisher at a time; persistent reservation survives crashes."""
    _require_regular_dir(state, "broker state")
    meta = state.stat()
    if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
        _fail("broker state directory must be owner-private")
    fd = os.open(state / ".publish.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        lock_meta = os.fstat(fd)
        if not stat.S_ISREG(lock_meta.st_mode) or lock_meta.st_uid != os.geteuid() or lock_meta.st_mode & 0o077:
            _fail("unsafe broker lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("another release is in progress")
        yield
    finally:
        os.close(fd)


def _reserve_release(state: Path, commit: str, request: dict[str, Any]) -> None:
    # One attempt per commit, even across a restart or a different bundle ID.
    # A crash or failed/uncertain publish requires operator reconciliation.
    try:
        fd = os.open(state / f"{commit}.reserved.json",
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        _fail("release already reserved; reconcile existing attempt before retry")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({k: request[k] for k in AUTH_FIELDS}, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    dfd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _digest(script: Path, bundle: Path) -> str:
    """Run the pinned bundle-digest script and return its single hex output."""
    if not script.is_file() or script.is_symlink():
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


def verify_main(repo_url: str, commit: str) -> str:
    """Return the current main tip, rejecting a commit that is not it."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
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
    size = sum(
        path.stat().st_size
        for path in bundle.rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    if size > MAX_BUNDLE_BYTES:
        _fail(f"bundle is {size} bytes, over the {MAX_BUNDLE_BYTES} byte limit")
    actual = _digest(digest_script, bundle)
    if actual != expected_sha256:
        _fail(f"bundle digest {actual} != expected {expected_sha256}")
    return bundle, actual


def _publish_environment(extra: dict[str, str] | None) -> dict[str, str]:
    env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
    if extra:
        if any(k not in PUBLISH_ENV_KEYS or not isinstance(v, str) for k, v in extra.items()):
            _fail("unauthorized publish environment variable")
        env.update(extra)
    return env


def handle_request(
    request: dict[str, Any],
    store: Path,
    digest_script: Path,
    publish_command: str,
    publish_env: dict[str, str] | None = None,
    repo_url: str | None = None,
    *,
    authorization_key: bytes,
    state: Path,
) -> dict[str, Any]:
    """Validate and publish one trusted main release.  Returns the receipt."""
    if not isinstance(request, dict):
        _fail("request must be a JSON object")
    verify_authorization(request, authorization_key)
    required = {"repository", "ref", "sha", "bundle_id", "bundle_sha256"}
    missing = sorted(required - set(request))
    if missing:
        _fail(f"request missing fields: {', '.join(missing)}")
    repository = request["repository"]
    ref = request["ref"]
    commit = request["sha"]
    bundle_id = request["bundle_id"]
    expected = request["bundle_sha256"]
    if repository != REPOSITORY:
        _fail("repository is not the configured Cortex repository")
    if ref != "refs/heads/main":
        _fail(f"ref must be refs/heads/main, got {ref!r}")
    if not isinstance(commit, str) or not isinstance(bundle_id, str) or not isinstance(expected, str):
        _fail("commit, bundle_id and bundle_sha256 must be strings")

    if not BUNDLE_ID_RE.fullmatch(bundle_id) or not bundle_id.startswith(commit + "-"):
        _fail("bundle id must bind the exact commit")
    repo = repo_url or f"https://github.com/{REPOSITORY}"
    main_tip = verify_main(repo, commit)
    bundle, actual = verify_bundle(store, bundle_id, expected, digest_script)

    # Stage a fresh private copy.  The immutable store entry is never replaced
    # or executed in place.
    try:
        with _release_lock(state), tempfile.TemporaryDirectory(prefix="aift-broker-") as tmp:
            staging = Path(tmp) / "bundle"
            shutil.copytree(bundle, staging, symlinks=False)
            staged_digest = _digest(digest_script, staging)
            if staged_digest != expected:
                _fail(f"staged bundle digest {staged_digest} != expected {expected}")
            marker = staging / "commit.txt"
            if not marker.is_file() or marker.is_symlink() or marker.read_bytes() != (commit + "\n").encode():
                _fail("bundle commit marker mismatch")
            verify_authorization(request, authorization_key)
            verify_main(repo, commit)
            clean_env = _publish_environment(publish_env)
            clean_env["HOME"] = tmp
            _reserve_release(state, commit, request)
            result = subprocess.run(
                publish_command,
                shell=True,
                cwd=staging,
                env=clean_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
                timeout=1800,
            )
            if result.returncode != 0:
                _fail(f"publish command failed with {result.returncode}")
            receipt = {
                "schema": SCHEMA,
                "repository": repository,
                "commit": commit,
                "main_tip": main_tip,
                "bundle_id": bundle_id,
                "bundle_sha256": expected,
                "verified_at": _now(),
                "verification_receipt_sha256": request["verification_receipt_sha256"],
                "publish_command": publish_command.split()[0] if publish_command.split() else "",
                "note": (
                    "Main tip, immutable bundle digest and fresh staging verified; "
                    "this receipt is not a signature and is not production acceptance."
                ),
            }
            print(json.dumps(receipt, sort_keys=True), flush=True)
            return receipt
    except BrokerError:
        raise
    except Exception as exc:  # noqa: BLE001 - preserve a stable rejection
        _fail(f"publish failed before completion: {type(exc).__name__}: {exc}")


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
    *,
    authorization_key: bytes,
    state: Path,
) -> dict[str, Any]:
    if signature is None:
        _fail("webhook signature is required")
    if hmac.compare_digest(secret.encode(), authorization_key):
        _fail("webhook and release authorization keys must differ")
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
        authorization_key=authorization_key,
        state=state,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIFT trusted main-only release broker")
    parser.add_argument("--request", type=Path, help="JSON release request file")
    parser.add_argument("--store", type=Path, required=True, help="immutable bundle store root")
    parser.add_argument("--digest-script", type=Path, required=True, help="pinned bundle digest script")
    parser.add_argument("--publish-command", required=True, help="trusted publish command run from staging")
    parser.add_argument("--publish-env", type=Path, help="JSON object of publish environment values")
    parser.add_argument("--repo-url", help="override main remote (default https://github.com/<repository>)")
    parser.add_argument("--out", type=Path, help="write the receipt JSON here as well")
    parser.add_argument("--authorization-key-file", type=Path, required=True,
                        help="owner-private key from the separately trusted verifier")
    parser.add_argument("--state", type=Path, required=True,
                        help="persistent owner-private broker state directory")
    parser.add_argument("--enable-publish", action="store_true", help="explicit operator activation")
    parser.add_argument("--webhook-secret-file", type=Path, help="owner-private webhook key file")
    parser.add_argument("--signature", help="GitHub-style sha256=... webhook signature")
    parser.add_argument("--payload", help="raw webhook JSON payload")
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

    try:
        if not args.enable_publish:
            _fail("publish is disabled; explicit operator activation required")
        authorization_key = _read_private_key(args.authorization_key_file)
        if args.webhook_secret_file is not None:
            if not args.signature or args.payload is None:
                _fail("webhook mode requires --signature and --payload")
            receipt = handle_webhook(
                args.payload.encode(),
                args.signature,
                _read_private_key(args.webhook_secret_file).decode("utf-8"),
                args.store,
                args.digest_script,
                args.publish_command,
                publish_env=publish_env,
                repo_url=args.repo_url,
                authorization_key=authorization_key,
                state=args.state,
            )
        else:
            if args.request is None:
                _fail("--request is required unless webhook mode is used")
            request_path: Path = args.request
            request = json.loads(request_path.read_text(encoding="utf-8"))
            receipt = handle_request(
                request,
                args.store,
                args.digest_script,
                args.publish_command,
                publish_env=publish_env,
                repo_url=args.repo_url,
                authorization_key=authorization_key,
                state=args.state,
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())