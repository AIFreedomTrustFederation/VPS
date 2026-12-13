#!/usr/bin/env python3
"""Blue/green promotion for a Federation static application.

The gateway routes by a small atomic state file (active.json). This script
starts a candidate origin, verifies it end to end, then swaps the state file
with os.replace (atomic). Any failure before the swap leaves the live target
untouched. The previous origin is drained after the swap and its bundle kept
for --rollback.

No deployment is performed by this module alone: the gateway must already be
configured to read active.json.
"""
from __future__ import annotations

import argparse
import fcntl
import stat
import math
from contextlib import contextmanager
import json
import re
import tempfile
import os
import signal
import select
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import serve  # noqa: E402

HERE = Path(__file__).resolve().parent
SERVE = HERE / "serve.py"
REPO = "AIFreedomTrustFederation/c-848263"


def log(event: str, **fields) -> None:
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
    record.update(fields)
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def state_path(runtime: Path, app: str) -> Path:
    return runtime / "apps" / app / "active.json"


def read_state(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("unsafe active state")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("active state too large")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid active state")
    return value


@contextmanager
def promotion_lock(runtime: Path, app: str):
    """Serialize both CLI operations. Runtime ancestry is operator controlled."""
    directory = runtime / "apps" / app
    for path in (runtime, runtime / "apps", directory):
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("unsafe promotion state directory")
    fd = os.open(directory / ".promotion.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("unsafe promotion lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def process_identity(pid: int) -> dict:
    """Linux boot/start identity; never use an integer PID alone for draining."""
    if type(pid) is not int or pid <= 1:
        raise ValueError("invalid origin PID")
    proc = Path("/proc") / str(pid)
    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    return {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "start_ticks": int(fields[19]), "uid": proc.stat().st_uid}


def drain_origin(state: dict, grace: float) -> bool:
    """Only signal an exact previously recorded origin using a Linux pidfd.

    A missing identity, unsupported kernel, stale process or mismatch must
    leave the process untouched for operator reconciliation.
    """
    pid = state.get("pid")
    expected = state.get("process_identity")
    if type(pid) is not int or pid <= 1 or not isinstance(expected, dict):
        return False
    fd = None
    try:
        fd = os.pidfd_open(pid)
        identity = process_identity(pid)
        if identity != expected or (os.geteuid() != 0 and identity["uid"] != os.geteuid()):
            return False
        argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
        command = [os.fsencode(SERVE), b"--root", os.fsencode(state["bundle"]),
                   b"--port", str(state["port"]).encode(), b"--bind", b"127.0.0.1",
                   b"--expected-commit", state["commit"].encode(),
                   b"--expected-digest", state["digest"].encode(),
                   b"--app", state["app"].encode()]
        if argv[1:] != command + [b""]:
            return False
        time.sleep(grace)
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        return bool(poller.poll(10000))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False
    finally:
        if fd is not None:
            os.close(fd)


class StateCommitUncertain(OSError):
    """The routing pointer was replaced but durability was not confirmed."""


def write_state_atomic(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".active-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise StateCommitUncertain("active pointer replaced; durability unconfirmed") from exc
    finally:
        tmp.unlink(missing_ok=True)


def start_origin(root: Path, port: int, commit: str, digest: str, app: str, log: Path,
                 account=None) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "ab") as log_handle:
        info = os.fstat(log_handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("unsafe origin log")
        identity = {} if account is None else {"user": account.pw_uid, "group": account.pw_gid,
                                                "extra_groups": [], "cwd": "/"}
        return subprocess.Popen(
            [sys.executable, str(SERVE), "--root", str(root), "--port", str(port),
             "--bind", "127.0.0.1", "--expected-commit", commit, "--expected-digest", digest,
             "--app", app],
            env={"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT, text=True,
            **identity,
        )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "origin redirect refused", headers, fp)


def wait_ready(port: int, commit: str, digest: str, timeout: float, proc: subprocess.Popen) -> dict:
    deadline = time.monotonic() + timeout
    last = ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("candidate process exited")
        try:
            with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    raw = resp.read(65537)
                    if len(raw) > 65536:
                        raise ValueError("origin health exceeds bound")
                    data = json.loads(raw)
                    integrity = data.get("integrity")
                    if (proc.poll() is None and data.get("ready") is True
                            and data.get("commit") == commit and data.get("digest") == digest
                            and isinstance(integrity, dict) and integrity.get("state") == "verified"
                            and integrity.get("served_from") == "verified-memory-snapshot"
                            and integrity.get("disk_digest") == digest):
                        return data
                    last = f"ready payload mismatch: {data}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = str(exc)
        time.sleep(0.1)
    raise RuntimeError(f"candidate not healthy: {last}")


def boundary_refusal(health: dict, allow_writable: bool) -> str | None:
    """The served tree must be outside what the origin process can modify.

    Fixtures and same-user lab hosts may opt out explicitly; the receipt keeps
    the reported boundary either way, so the exception stays visible.
    """
    boundary = health.get("write_boundary")
    if not isinstance(boundary, dict) or not isinstance(boundary.get("origin_can_modify"), bool):
        return "write_boundary_unreported"
    if boundary["origin_can_modify"] and not allow_writable:
        return "origin_can_modify_release"
    return None


def stop_process(proc: subprocess.Popen | None, grace: float) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def pending_path(state: Path) -> Path:
    return state.parent / "pending-transition.json"


def require_no_pending(state: Path) -> None:
    if os.path.lexists(pending_path(state)):
        raise ValueError("previous production transition requires reconciliation")


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_once(path: Path, payload: dict) -> None:
    # Publish only complete, synced JSON; never overwrite previous evidence.
    fd, name = tempfile.mkstemp(prefix=".transition-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def begin_transition(state: Path, new_state: dict) -> None:
    transition_id = new_state.get("transition_id")
    if not isinstance(transition_id, str) or not re.fullmatch(r"[a-f0-9]{64}", transition_id):
        raise ValueError("production transition identity required")
    write_once(pending_path(state), {"transition_id": transition_id,
                                    "candidate": new_state, "outcome": "PENDING_RECONCILIATION"})


def finish_transition(state: Path, new_state: dict, drained: bool) -> bool:
    """Hold later production changes until the effect and prior drain are durable."""
    try:
        pending = read_state(pending_path(state))
        if not pending or pending.get("transition_id") != new_state["transition_id"]:
            raise ValueError("pending transition identity mismatch")
        directory = state.parent / "transitions"
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("unsafe transition receipt directory")
        sync_directory(state.parent)
        write_once(directory / (new_state["transition_id"] + ".json"),
                   {"schema": "aift.cortex.transition-receipt.v1", "state": new_state,
                    "outcome": "ACTIVE_DRAIN_CONFIRMED" if drained else "ACTIVE_DRAIN_UNCONFIRMED"})
        if not drained:
            log("transition_uncertain", reason="prior_origin_drain_unconfirmed")
            return False
        pending_path(state).unlink()
        sync_directory(state.parent)
        return True
    except (OSError, ValueError, KeyError):
        log("transition_uncertain", reason="transition_receipt_or_hold_cleanup_unconfirmed")
        return False


def commit_candidate(state: Path, new_state: dict, proc: subprocess.Popen) -> bool:
    """On uncertain durability, keep both origins alive for reconciliation."""
    try:
        if new_state.get("fixture_only") is False:
            begin_transition(state, new_state)
        write_state_atomic(state, new_state)
    except StateCommitUncertain:
        log("transition_uncertain", reason="active_pointer_replaced_durability_unconfirmed",
            candidate_pid=proc.pid, candidate_commit=new_state["commit"])
        return False
    except (OSError, ValueError) as exc:
        stop_process(proc, 2)
        log("transition_refused", reason="state_write_before_replace_failed", error=str(exc))
        return False
    return True


def transition_evidence(args, health, identity, proc):
    admission = getattr(args, "admission", None)
    if admission is None:
        if not getattr(args, "fixture_mode", False):
            stop_process(proc, 2)
            raise ValueError("production admission required")
        return {"fixture_only": True}
    try:
        return admission.reserve(health, identity)
    except Exception:
        stop_process(proc, 2)
        raise


def promote(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime)
    app = args.app
    state = state_path(runtime, app)
    bundle = Path(args.bundle).resolve()
    current = read_state(state)
    admission = getattr(args, "admission", None)

    # Verify the exact candidate before any process starts.
    try:
        release = serve.Release(bundle, args.expected_commit, REPO, args.expected_digest or None,
                                retain=False)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        log("promote_refused", reason="verify_failed", error=str(exc))
        return 3

    candidate_port = args.candidate_port or free_port()
    previous = None
    if current:
        if current.get("port") == candidate_port:
            log("promote_refused", reason="candidate_port_is_active")
            return 3
        if not current.get("port") or not isinstance(current.get("digest"), str) or not re.fullmatch(r"[a-f0-9]{64}", current["digest"]):
            log("promote_refused", reason="missing_previous_integrity")
            return 3
        previous = current

    log("candidate_starting", app=app, port=candidate_port, commit=release.commit,
        digest=release.digest, bundle=str(bundle))
    proc = start_origin(bundle, candidate_port, release.commit, release.digest, app,
                       runtime / "apps" / app / "candidate.log",
                       admission.account if admission else None)
    try:
        health = wait_ready(candidate_port, release.commit, release.digest, args.health_timeout, proc)
        identity = process_identity(proc.pid)
    except (RuntimeError, ValueError, OSError) as exc:
        stop_process(proc, 2)
        log("promote_refused", reason="candidate_unhealthy", error=str(exc))
        return 4
    refusal = boundary_refusal(health, args.allow_origin_writable_root)
    if refusal:
        stop_process(proc, 2)
        log("promote_refused", reason=refusal, write_boundary=health.get("write_boundary"))
        return 4

    old_pid = None
    if previous and previous.get("pid"):
        try:
            old_pid = int(previous["pid"])
        except (TypeError, ValueError):
            old_pid = None

    new_state = {
        "app": app,
        "port": candidate_port,
        "commit": release.commit,
        "digest": release.digest,
        "bundle": str(bundle),
        "files": release.file_count,
        "pid": proc.pid,
        "process_identity": identity,
        "previous_port": previous.get("port") if previous else None,
        "previous_pid": old_pid,
        "previous_bundle": previous.get("bundle") if previous else None,
        "previous_commit": previous.get("commit") if previous else None,
        "previous_digest": previous.get("digest") if previous else None,
        "previous_promotion_subject": previous.get("promotion_subject") if previous else None,
        "promoted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health,
    }
    # Recheck live authorization after readiness and before the durable attempt.
    new_state.update(transition_evidence(args, health, identity, proc))
    if proc.poll() is not None:
        log("transition_refused", reason="candidate_exited_before_switch")
        return 4
    # Atomic switch: this is the only moment traffic can move.
    if not commit_candidate(state, new_state, proc):
        return 4
    log("promoted", app=app, port=candidate_port, commit=release.commit,
        digest=release.digest, previous_port=new_state["previous_port"])

    drained = not previous or drain_origin(previous, args.drain_grace)
    if not drained:
        log("drain_unconfirmed", reason="origin_identity_or_pidfd_unavailable")
    if new_state.get("fixture_only") is False:
        if not finish_transition(state, new_state, drained):
            return 4
    else:
        receipt = runtime / "receipts" / f"{app}.jsonl"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": "promote", **new_state}, sort_keys=True) + "\n")
    print(json.dumps({"event": "GREEN", "app": app, "port": candidate_port,
                     "commit": release.commit, "digest": release.digest}, separators=(",", ":")))
    return 0


def rollback(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime)
    app = args.app
    state = state_path(runtime, app)
    current = read_state(state)
    admission = getattr(args, "admission", None)
    if not current or not current.get("previous_bundle"):
        log("rollback_refused", reason="no_previous_target")
        return 5
    bundle = Path(current["previous_bundle"])
    commit = current["previous_commit"]
    if not commit:
        log("rollback_refused", reason="missing_previous_commit")
        return 5
    # Recompute and compare against the digest recorded at prior promotion.
    # Legacy state lacking that binding requires explicit operator recovery.
    expected = current.get("previous_digest")
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        log("rollback_refused", reason="missing_previous_digest")
        return 3
    try:
        release = serve.Release(bundle, commit, REPO, expected, retain=False)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        log("rollback_refused", reason="previous_unverified", error=str(exc))
        return 3

    candidate_port = args.candidate_port or free_port()
    if candidate_port == current.get("port"):
        log("rollback_refused", reason="candidate_port_is_active")
        return 3
    log("rollback_candidate_starting", app=app, port=candidate_port, commit=commit)
    proc = start_origin(bundle, candidate_port, commit, release.digest, app,
                       runtime / "apps" / app / "rollback.log",
                       admission.account if admission else None)
    try:
        health = wait_ready(candidate_port, commit, release.digest, args.health_timeout, proc)
        identity = process_identity(proc.pid)
    except (RuntimeError, ValueError, OSError) as exc:
        stop_process(proc, 2)
        log("rollback_refused", reason="candidate_unhealthy", error=str(exc))
        return 4
    refusal = boundary_refusal(health, args.allow_origin_writable_root)
    if refusal:
        stop_process(proc, 2)
        log("rollback_refused", reason=refusal, write_boundary=health.get("write_boundary"))
        return 4

    new_state = dict(current)
    new_state.update({
        "port": candidate_port,
        "commit": commit,
        "digest": release.digest,
        "bundle": str(bundle),
        "files": release.file_count,
        "pid": proc.pid,
        "process_identity": identity,
        "previous_port": current.get("port"),
        "previous_pid": current.get("pid"),
        "previous_bundle": current.get("bundle"),
        "previous_commit": current.get("commit"),
        "previous_digest": current.get("digest"),
        "previous_promotion_subject": current.get("promotion_subject"),
        "rolled_back_from": current.get("commit"),
        "rolled_back_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health,
    })
    new_state.update(transition_evidence(args, health, identity, proc))
    if proc.poll() is not None:
        log("transition_refused", reason="candidate_exited_before_switch")
        return 4
    if not commit_candidate(state, new_state, proc):
        return 4
    drained = drain_origin(current, args.drain_grace)
    if not drained:
        log("drain_unconfirmed", reason="origin_identity_or_pidfd_unavailable")
    if new_state.get("fixture_only") is False and not finish_transition(state, new_state, drained):
        return 4
    log("rolled_back", app=app, port=candidate_port, commit=commit)
    print(json.dumps({"event": "ROLLED_BACK", "app": app, "port": candidate_port,
                     "commit": commit}, separators=(",", ":")))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Blue/green promote or rollback a static release")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture-mode", action="store_true", help="isolated temporary runtime only")
    mode.add_argument("--production", action="store_true", help="requires authenticated transition and commissioned host")
    p.add_argument("--runtime", required=True, type=Path)
    p.add_argument("--app", required=True)
    p.add_argument("--bundle", type=Path)
    p.add_argument("--expected-commit", default="")
    p.add_argument("--expected-digest", default="")
    p.add_argument("--candidate-port", type=int)
    p.add_argument("--health-timeout", type=float, default=30)
    p.add_argument("--drain-grace", type=float, default=2)
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--allow-origin-writable-root", action="store_true",
                   help="fixtures/same-user labs only: accept an origin that can modify its release")
    for option in ("stage-store", "origin-store", "stage-receipt", "preflight",
                   "stage-receipt-key-file", "aift-os-root", "app-key-file",
                   "producer-keys", "verifier-keys", "promotion-keys",
                   "promotion-authorization", "promotion-state"):
        p.add_argument("--" + option, type=Path)
    p.add_argument("--origin-user")
    return p


def main() -> int:
    args = build_parser().parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.app):
        log("refused", reason="invalid_app")
        return 2
    if not args.rollback and (not re.fullmatch(r"[a-f0-9]{40}", args.expected_commit)
                              or not re.fullmatch(r"[a-f0-9]{64}", args.expected_digest)):
        log("refused", reason="expected_commit_and_digest_required")
        return 2
    if (not args.runtime.is_absolute() or
            not math.isfinite(args.health_timeout) or not 0 < args.health_timeout <= 300 or
            not math.isfinite(args.drain_grace) or not 0 <= args.drain_grace <= 60 or
            (args.candidate_port is not None and not 1024 <= args.candidate_port <= 65535)):
        log("refused", reason="invalid_runtime_or_limits")
        return 2
    if args.rollback and args.bundle:
        log("refused", reason="bundle_not_used_with_rollback")
        return 2
    if not args.rollback and not args.bundle:
        log("refused", reason="bundle_required")
        return 2
    try:
        if args.fixture_mode:
            # Do not trust caller-controlled TMPDIR to classify production state.
            temp = Path("/tmp").resolve()
            resolved = args.runtime.resolve()
            if resolved == temp or not resolved.is_relative_to(temp):
                raise ValueError("fixture runtime must be an isolated temporary directory")
            if any(getattr(args, key) for key in ("stage_store", "origin_store", "stage_receipt", "preflight",
                       "stage_receipt_key_file", "aift_os_root", "app_key_file", "producer_keys",
                       "verifier_keys", "promotion_keys", "promotion_authorization", "promotion_state", "origin_user")):
                raise ValueError("fixture mode cannot accept production authorization inputs")
        else:
            if os.geteuid() != 0 or args.allow_origin_writable_root:
                raise ValueError("production requires a root controller and no fixture opt-out")
            import production_admission
            production_admission.root_managed(args.runtime, private=True)
        args.admission = None
        with promotion_lock(args.runtime, args.app):
            if args.production:
                import production_admission
                require_no_pending(state_path(args.runtime, args.app))
                args.admission = production_admission.Admission(args, read_state(state_path(args.runtime, args.app)))
            return rollback(args) if args.rollback else promote(args)
    except BlockingIOError:
        log("refused", reason="promotion_lock_busy")
        return 6
    except (OSError, ValueError, KeyError):
        log("refused", reason="state_or_execution_error_reconcile_before_retry")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())