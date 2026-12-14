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
from contextlib import contextmanager, nullcontext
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
AIFT_OS_PIN = "4091519872a7f7a63def8ebe98d1ff50b5f1b48e"
FEDERATION_APP_ID = 5861093
AUTH_DOMAIN = b"aift.cortex.release-authorization.v1\x00"
STAGE_DOMAIN = b"aift.cortex.stage-receipt.v1\x00"
AUTH_FIELDS = frozenset({"repository", "ref", "sha", "bundle_id", "bundle_sha256",
                         "expires_at", "verification_receipt_sha256"})
MAX_AUTH_LIFETIME = 900
MAX_PROVENANCE_AGE = 3600
MAX_PROVENANCE_BYTES = 65536
RELEASE_SUBJECT = ("repository", "ref", "sha", "bundle_id", "bundle_sha256")
PRODUCER_SCHEMA = "aift.cortex.build-evidence.v1"
VERIFIER_SCHEMA = "aift.cortex.bundle-verification.v1"
REQUIRED_CHECKS = frozenset({"source_binding", "bundle_digest", "dependency_lock",
                              "tests", "secret_scan", "browser_acceptance"})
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


def _canonical(value: Any) -> bytes:
    # Same canonical JSON encoding as AIFT-OS evidence.canonical.
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def _envelope_digest(envelope: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(envelope)).hexdigest()


def _read_provenance(path: Path) -> dict[str, Any]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            _fail("provenance must be a regular file")
        data = stream.read(MAX_PROVENANCE_BYTES + 1)
    if len(data) > MAX_PROVENANCE_BYTES:
        _fail("provenance exceeds byte limit")
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                _fail("duplicate provenance JSON field")
            obj[key] = value
        return obj
    result = json.loads(data, object_pairs_hook=unique)
    if not isinstance(result, dict):
        _fail("provenance must be an object")
    return result


def _trusted_registry(path: Path, evidence):
    """Use the existing enrolled Ed25519 public-key registry, with distinct roles."""
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        _fail("trusted registry must be an absolute directory")
    info = path.stat()
    if info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
        _fail("trusted registry must not be writable by other users")
    entries = sorted(path.glob("*.pem"))
    if not 1 <= len(entries) <= 100:
        _fail("trusted registry must contain 1..100 enrolled keys")
    pems, hosts = [], []
    for entry in entries:
        if not evidence.HOST.fullmatch(entry.stem):
            _fail("invalid enrolled host identifier")
        fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid not in {0, os.geteuid()}
                    or meta.st_mode & 0o022):
                _fail("unsafe enrolled public key")
            pem = stream.read(4097)
        if not 1 <= len(pem) <= 4096 or b"PRIVATE KEY" in pem:
            _fail("invalid enrolled public key")
        pems.append(pem)
        hosts.append(entry.stem)
    registry = evidence.TrustedKeys(pems, hosts)
    if len(registry.keys) != len(entries):
        _fail("duplicate enrolled key")
    return registry


def verify_provenance(request: dict[str, Any], provenance: dict[str, Any],
                      producer_keys, verifier_keys) -> dict[str, str]:
    """Verify independent role enrollment and signatures on the exact release subject.

    This is an artifact authorization gate, not AIFT-OS completion credit.
    The verifier host must actually execute the declared checks under its own
    commissioned policy. The broker verifies signatures, not physical independence.
    """
    if not isinstance(provenance, dict) or set(provenance) != {"producer", "verifier"}:
        _fail("both signed producer and independent verifier envelopes are required")
    producer, verifier = provenance["producer"], provenance["verifier"]
    for envelope in (producer, verifier):
        if (not isinstance(envelope, dict) or set(envelope) != {"statement", "signature"}
                or not isinstance(envelope["statement"], dict)
                or not isinstance(envelope["signature"], str)
                or len(envelope["signature"]) != 88):
            _fail("malformed signed provenance envelope")
    ps, vs = producer["statement"], verifier["statement"]
    common = set(RELEASE_SUBJECT) | {"schema", "host", "key_id", "completed_at", "outcome"}
    if set(ps) != common or set(vs) != common | {"producer_envelope_sha256", "checks"}:
        _fail("unexpected provenance statement fields")
    if ps["schema"] != PRODUCER_SCHEMA or vs["schema"] != VERIFIER_SCHEMA:
        _fail("unsupported provenance schema")
    now = int(time.time())
    for stmt in (ps, vs):
        if any(stmt[k] != request[k] for k in RELEASE_SUBJECT):
            _fail("provenance bound to a different release subject")
        if (type(stmt["completed_at"]) is not int or
                not now - MAX_PROVENANCE_AGE <= stmt["completed_at"] <= now):
            _fail("provenance timestamp expired or invalid")
        if stmt["outcome"] != "PASS":
            _fail("provenance outcome is not PASS")
        if (not isinstance(stmt["host"], str) or
                not isinstance(stmt["key_id"], str) or not SHA256_RE.fullmatch(stmt["key_id"])):
            _fail("invalid provenance identity")
    if vs["completed_at"] < ps["completed_at"]:
        _fail("verification predates build completion")
    if ps["host"] == vs["host"] or ps["key_id"] == vs["key_id"]:
        _fail("producer and verifier must be independently enrolled")
    if (set(producer_keys.keys) & set(verifier_keys.keys) or
            set(producer_keys.hosts.values()) & set(verifier_keys.hosts.values())):
        _fail("producer and verifier trust registries overlap")
    for envelope, stmt, registry in ((producer, ps, producer_keys), (verifier, vs, verifier_keys)):
        if registry.host_of(stmt["key_id"]) != stmt["host"] or not registry.verify(
                _canonical(stmt), envelope["signature"], stmt["key_id"]):
            _fail("provenance signature or enrolled host mismatch")
    if vs["producer_envelope_sha256"] != _envelope_digest(producer):
        _fail("verifier countersigned a different producer envelope")
    checks = vs["checks"]
    if (not isinstance(checks, dict) or set(checks) != REQUIRED_CHECKS or
            any(value is not True for value in checks.values())):
        _fail("independent verifier did not attest every required check")
    if request["verification_receipt_sha256"] != _envelope_digest(verifier):
        _fail("authorization does not bind the signed verifier envelope")
    return {"producer_key_id": ps["key_id"], "verifier_key_id": vs["key_id"],
            "producer_envelope_sha256": _envelope_digest(producer),
            "verifier_envelope_sha256": _envelope_digest(verifier)}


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
        yield fd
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


def _trusted_checkout_git(root: Path, *args) -> str:
    """One exact trusted repository exception, never a global safe.directory."""
    if not root.is_absolute() or ".." in root.parts:
        _fail("AIFT-OS must be an absolute trusted checkout path")
    for item in (*reversed(root.parents), root):
        info = item.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022):
            _fail("AIFT-OS checkout ancestry must be trusted")
    # Only standalone checkouts are supported, not caller-selected gitdirs.
    gitdir = root / ".git"
    info = gitdir.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}
            or info.st_mode & 0o022):
        _fail("AIFT-OS git metadata must be trusted")
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1"}
    return subprocess.run(
        ["git", "-c", "safe.directory=", "-c", f"safe.directory={root}",
         "-C", str(root), *args], env=env, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, check=True, timeout=30).stdout.strip()


def _app_api(root: Path, key_file: Path):
    """Reuse the existing reviewed AIFT-OS App client from an operator-managed checkout.

    The installation must be outside build-controlled storage. A clean Git
    checkpoint is a deployment precondition, not proof of host isolation.
    No App private key or installation token is passed to a child build.
    """
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        _fail("AIFT-OS must be an absolute trusted checkout path")
    if root.stat().st_mode & 0o022 or root.stat().st_uid not in {0, os.geteuid()}:
        _fail("AIFT-OS checkout must not be writable by other users")
    if key_file.is_symlink() or not key_file.is_file():
        _fail("App key must be a private regular file")
    meta = key_file.stat()
    if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
        _fail("App key must be owner-private")
    def git(*args):
        return _trusted_checkout_git(root, *args)
    try:
        if git("rev-parse", "HEAD") != AIFT_OS_PIN or git("status", "--porcelain", "--untracked-files=all", "--ignored", "--", "federation_automation") or git("status", "--porcelain", "--untracked-files=all"):
            _fail("AIFT-OS authentication checkout must be clean and at the reviewed pin")
        sys.path.insert(0, str(root))
        previous_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            from federation_automation import core, evidence
            if Path(evidence.__file__).resolve() != root / "federation_automation" / "evidence.py":
                _fail("unexpected AIFT-OS evidence module")
            if Path(core.__file__).resolve() != root / "federation_automation" / "core.py":
                _fail("unexpected AIFT-OS authentication module")
            if core.APP_ID != FEDERATION_APP_ID or core.OWNER != REPOSITORY.split("/")[0]:
                _fail("unexpected Federation App identity")
            # Existing App.token identifies the App and unique installation,
            # validates the requested repository and rejects excess permissions.
            return core.App(str(key_file)).token(REPOSITORY, core.READ), evidence
        finally:
            sys.dont_write_bytecode = previous_bytecode
            sys.path.remove(str(root))
    except BrokerError:
        raise
    except Exception:
        _fail("Federation App authentication or trusted checkout verification failed")


def verify_app_main(api, commit: str) -> str:
    """Read the exact canonical ref through the scoped Federation App API."""
    if not COMMIT_RE.fullmatch(commit):
        _fail("commit must be a 40-character lowercase Git SHA-1")
    try:
        result = api.request("GET", f"/repos/{REPOSITORY}/git/ref/heads/main")
    except Exception:
        _fail("authenticated canonical main lookup unavailable")
    if not isinstance(result, dict) or result.get("ref") != "refs/heads/main":
        _fail("canonical main response has the wrong ref")
    obj = result.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit" or obj.get("sha") != commit:
        _fail("commit is not the current main tip")
    return commit


def verify_main(repo_url: str, commit: str) -> str:
    """Fixture-only main lookup from a local test Git repository."""
    local = Path(repo_url)
    if not local.is_absolute() or not local.is_dir() or local.is_symlink():
        _fail("fixture remote must be a local absolute directory")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        _fail("commit must be a 40-character lowercase Git SHA-1")
    result = subprocess.run(
        ["git", "ls-remote", "--", repo_url, "refs/heads/main"],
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


def stage_verified_bundle(staging: Path, target: Path, commit: str, state: Path, lock_fd: int) -> dict:
    """Fixed adapter to existing Cortex staging; no shell or route activation.

    The target and its ancestry must be trusted, separate from active origins.
    The report hash is derived from the already digest-bound private copy.
    """
    if not target.is_absolute() or target.resolve() == state.resolve():
        _fail("separate absolute staging store required")
    if target.resolve().is_relative_to(state.resolve()) or state.resolve().is_relative_to(target.resolve()):
        _fail("staging store and broker state must not overlap")
    script = Path(__file__).resolve().parent.parent / "cortex" / "stage.py"
    report = staging / "preflight.json"
    if not report.is_file() or report.is_symlink() or report.stat().st_size > 8 * 1024 * 1024:
        _fail("missing or unsafe preflight report")
    report_hash = _sha256_file(report)
    # Inherit the already held lock into the fixed child so parent death does
    # not let another staging attempt proceed while that child is still writing.
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(script), str(staging), str(target), commit, report_hash,
         "--receipt-json"],
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        pass_fds=(lock_fd,), text=True, check=False, timeout=120,
    )
    expected = target / (commit + "-" + report_hash)
    try:
        observed = json.loads(result.stdout)
    except ValueError:
        _fail("Cortex staging receipt invalid; reconcile before retry")
    if (result.returncode != 0 or not isinstance(observed, dict)
            or set(observed) != {"staged_path", "served_root_sha256"}
            or observed["staged_path"] != str(expected)
            or not isinstance(observed["served_root_sha256"], str)
            or not SHA256_RE.fullmatch(observed["served_root_sha256"])
            or not expected.is_dir() or expected.is_symlink()):
        _fail("Cortex staging rejected; reconcile before retry")
    return {"staged_path": str(expected), "preflight_sha256": report_hash,
            "served_root_sha256": observed["served_root_sha256"],
            "outcome": "STAGED_NOT_PUBLISHED", "release_authorized": False}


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
    app_api=None,
    fixture_mode: bool = False,
    provenance=None,
    producer_keys=None,
    verifier_keys=None,
    stage_store: Path | None = None,
    stage_receipt_key: bytes | None = None,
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
    provenance_summary = None
    if fixture_mode:
        if not repo_url or app_api is not None or publish_env or provenance is not None or stage_receipt_key is not None:
            _fail("fixture mode requires a local test repository and no publish credentials")
        check_main = lambda: verify_main(repo_url, commit)
    else:
        if app_api is None or repo_url is not None:
            _fail("live release requires the scoped Federation App; remote overrides are forbidden")
        if provenance is None or producer_keys is None or verifier_keys is None:
            _fail("live release requires independently signed bundle provenance")
        provenance_summary = verify_provenance(request, provenance, producer_keys, verifier_keys)
        if (not isinstance(stage_receipt_key, bytes) or not 32 <= len(stage_receipt_key) <= 4096
                or hmac.compare_digest(stage_receipt_key, authorization_key)):
            _fail("live staging requires a distinct broker receipt key")
        check_main = lambda: verify_app_main(app_api, commit)
    # Live shell publication remains disabled until protected promotion,
    # rollback and independent signing are commissioned. Fixtures retain the
    # existing command seam to exercise broker rejection and receipt behavior.
    if not fixture_mode and stage_store is None:
        _fail("live publication disabled; fixed private staging only")
    if stage_store is not None:
        if not stage_store.is_absolute() or stage_store.is_symlink():
            _fail("staging store must be an absolute real directory")
        if publish_command or publish_env:
            _fail("staging cannot accept a publish command or publish credentials")
        if stage_store.resolve().is_relative_to(store.resolve()) or store.resolve().is_relative_to(stage_store.resolve()):
            _fail("staging and incoming bundle stores must not overlap")
    elif not isinstance(publish_command, str) or not publish_command.strip():
        _fail("fixture publish command must not be blank")
    main_tip = check_main()
    bundle, actual = verify_bundle(store, bundle_id, expected, digest_script)

    # Stage a fresh private copy.  The immutable store entry is never replaced
    # or executed in place.
    try:
        with _release_lock(state), (_release_lock(stage_store) if stage_store is not None
                                    else nullcontext()) as stage_lock_fd, tempfile.TemporaryDirectory(prefix="aift-broker-") as tmp:
            staging = Path(tmp) / "bundle"
            shutil.copytree(bundle, staging, symlinks=True)
            staged_digest = _digest(digest_script, staging)
            if staged_digest != expected:
                _fail(f"staged bundle digest {staged_digest} != expected {expected}")
            marker = staging / "commit.txt"
            if not marker.is_file() or marker.is_symlink() or marker.read_bytes() != (commit + "\n").encode():
                _fail("bundle commit marker mismatch")
            clean_env = _publish_environment(publish_env)
            clean_env["HOME"] = tmp
            # Network lookup can take longer than the remaining validity.
            # Both locks are held before the final freshness check/reservation.
            check_main()
            if not fixture_mode:
                provenance_summary = verify_provenance(request, provenance, producer_keys, verifier_keys)
            verify_authorization(request, authorization_key)
            _reserve_release(state, commit, request)
            if stage_store is not None:
                staged = stage_verified_bundle(staging, stage_store, commit, state, stage_lock_fd)
                receipt = {"schema": "aift.cortex.broker-stage-receipt.v1",
                           "repository": repository, "ref": ref, "commit": commit,
                           "bundle_id": bundle_id, "bundle_sha256": expected,
                           "fixture_only": fixture_mode, "provenance": provenance_summary,
                           "verification_receipt_sha256": request["verification_receipt_sha256"],
                           **staged}
                if not fixture_mode:
                    receipt["stage_receipt_mac"] = hmac.new(
                        stage_receipt_key, STAGE_DOMAIN + _canonical(receipt), hashlib.sha256).hexdigest()
                print(json.dumps(receipt, sort_keys=True), flush=True)
                return receipt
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
                "main_verification": "local-fixture" if fixture_mode else "federation-app",
                "fixture_only": fixture_mode,
                "provenance": provenance_summary,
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
    app_api=None,
    fixture_mode: bool = False,
    provenance=None,
    producer_keys=None,
    verifier_keys=None,
    stage_store: Path | None = None,
    stage_receipt_key: bytes | None = None,
) -> dict[str, Any]:
    if signature is None:
        _fail("webhook signature is required")
    if (hmac.compare_digest(secret.encode(), authorization_key) or
            (stage_receipt_key is not None and hmac.compare_digest(secret.encode(), stage_receipt_key))):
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
        app_api=app_api,
        fixture_mode=fixture_mode,
        provenance=provenance,
        producer_keys=producer_keys,
        verifier_keys=verifier_keys,
        stage_store=stage_store,
        stage_receipt_key=stage_receipt_key,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIFT trusted main-only release broker")
    parser.add_argument("--request", type=Path, help="JSON release request file")
    parser.add_argument("--store", type=Path, required=True, help="immutable bundle store root")
    parser.add_argument("--digest-script", type=Path, required=True, help="pinned bundle digest script")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--publish-command", help="fixture-only command; live shell publication disabled")
    action.add_argument("--stage-store", type=Path, help="private Cortex staging store; no route activation")
    parser.add_argument("--publish-env", type=Path, help="JSON object of publish environment values")
    parser.add_argument("--fixture-mode", action="store_true",
                        help="local test repository only; never use for a real release")
    parser.add_argument("--repo-url", help="local Git directory, fixture mode only")
    parser.add_argument("--aift-os-root", type=Path, help="operator-managed AIFT-OS checkout at reviewed pin")
    parser.add_argument("--app-key-file", type=Path, help="owner-private existing Federation App PEM")
    parser.add_argument("--provenance", type=Path, help="signed producer and verifier envelopes")
    parser.add_argument("--producer-keys", type=Path, help="enrolled producer public-key directory")
    parser.add_argument("--verifier-keys", type=Path, help="separate enrolled verifier public-key directory")
    parser.add_argument("--stage-receipt-key-file", type=Path, help="distinct owner-private stage receipt key")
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
            _fail("broker execution is disabled; explicit operator activation required")
        if args.stage_store is not None and args.publish_env:
            _fail("staging cannot use publish credentials")
        if not args.fixture_mode and args.publish_command is not None:
            _fail("live publication disabled; fixed private staging only")
        authorization_key = _read_private_key(args.authorization_key_file)
        provenance = producer_keys = verifier_keys = stage_receipt_key = None
        if args.fixture_mode:
            if (args.app_key_file or args.aift_os_root or not args.repo_url or args.publish_env
                    or args.provenance or args.producer_keys or args.verifier_keys or args.stage_receipt_key_file):
                _fail("fixture mode cannot use App, provenance registry or publish credentials")
            app_api = None
        else:
            if args.repo_url or not args.app_key_file or not args.aift_os_root:
                _fail("live release requires Federation App authentication without remote overrides")
            if not (args.provenance and args.producer_keys and args.verifier_keys):
                _fail("live release requires provenance and separate enrolled key registries")
            if not args.stage_receipt_key_file:
                _fail("live staging requires a distinct broker receipt key")
            stage_receipt_key = _read_private_key(args.stage_receipt_key_file)
            if hmac.compare_digest(stage_receipt_key, authorization_key):
                _fail("stage receipt and release authorization keys must differ")
            app_api, evidence = _app_api(args.aift_os_root, args.app_key_file)
            provenance = _read_provenance(args.provenance)
            producer_keys = _trusted_registry(args.producer_keys, evidence)
            verifier_keys = _trusted_registry(args.verifier_keys, evidence)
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
                app_api=app_api,
                fixture_mode=args.fixture_mode,
                provenance=provenance,
                producer_keys=producer_keys,
                verifier_keys=verifier_keys,
                stage_store=args.stage_store,
                stage_receipt_key=stage_receipt_key,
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
                app_api=app_api,
                fixture_mode=args.fixture_mode,
                provenance=provenance,
                producer_keys=producer_keys,
                verifier_keys=verifier_keys,
                stage_store=args.stage_store,
                stage_receipt_key=stage_receipt_key,
            )
    except BrokerError as exc:
        print(json.dumps({"event": "broker_rejected", "error": str(exc)}))
        return 4
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "broker_rejected", "error": f"internal error: {type(exc).__name__}"}))
        return 4

    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            # Sync a private complete copy before publishing without replacement.
            fd, name = tempfile.mkstemp(prefix=".receipt-", dir=args.out.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(name, args.out, follow_symlinks=False)
                dfd = os.open(args.out.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            finally:
                Path(name).unlink(missing_ok=True)
        except OSError:
            print(json.dumps({"event": "receipt_copy_failed_after_completed_attempt",
                              "action": "recover completed receipt from stdout; do not retry"}),
                  file=sys.stderr)
            return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())