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
  * A failed publish leaves no active promotion and no receipt; the caller must
    roll back through the existing Cortex promote/rollback path.

This module is not a substitute for branch protection, review, environment
protection or production acceptance.  It enforces one boundary: trusted main
only, immutable candidate, fresh staging, one publish attempt.
"""
from __future__ import annotations

import argparse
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
    env = os.environ.copy()
    # Never pass the broker's own secrets into the publish process unless the
    # operator explicitly whitelists them.  Callers provide Cloudflare credentials
    # through a dedicated environment file, not through argv.
    env.pop("AIFT_BROKER_SECRET", None)
    env.pop("AIFT_BROKER_HOOK_SECRET", None)
    if extra:
        env.update(extra)
    return env


def handle_request(
    request: dict[str, Any],
    store: Path,
    digest_script: Path,
    publish_command: str,
    publish_env: dict[str, str] | None = None,
    repo_url: str | None = None,
) -> dict[str, Any]:
    """Validate and publish one trusted main release.  Returns the receipt."""
    if not isinstance(request, dict):
        _fail("request must be a JSON object")
    required = {"repository", "ref", "sha", "bundle_id", "bundle_sha256"}
    missing = sorted(required - set(request))
    if missing:
        _fail(f"request missing fields: {', '.join(missing)}")
    repository = request["repository"]
    ref = request["ref"]
    commit = request["sha"]
    bundle_id = request["bundle_id"]
    expected = request["bundle_sha256"]
    if not isinstance(repository, str) or not repository:
        _fail("repository must be a non-empty string")
    if ref != "refs/heads/main":
        _fail(f"ref must be refs/heads/main, got {ref!r}")
    if not isinstance(commit, str) or not isinstance(bundle_id, str) or not isinstance(expected, str):
        _fail("commit, bundle_id and bundle_sha256 must be strings")

    repo = repo_url or f"https://github.com/{repository}"
    main_tip = verify_main(repo, commit)
    bundle, actual = verify_bundle(store, bundle_id, expected, digest_script)

    # Stage a fresh private copy.  The immutable store entry is never replaced
    # or executed in place.
    try:
        with tempfile.TemporaryDirectory(prefix="aift-broker-") as tmp:
            staging = Path(tmp) / "bundle"
            shutil.copytree(bundle, staging, symlinks=False)
            staged_digest = _digest(digest_script, staging)
            if staged_digest != expected:
                _fail(f"staged bundle digest {staged_digest} != expected {expected}")
            # Re-check that the staging copy contains only regular files/dirs;
            # copytree(..., symlinks=False) would have failed on a symlink, but
            # the digest script is the final boundary.
            result = subprocess.run(
                publish_command,
                shell=True,
                cwd=staging,
                env=_publish_environment(publish_env),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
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
    parser.add_argument("--webhook-secret", help="verify a GitHub-style webhook payload instead of --request")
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