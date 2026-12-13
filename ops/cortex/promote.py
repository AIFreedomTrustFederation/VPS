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
import json
import re
import tempfile
import os
import signal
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
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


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
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        tmp.unlink(missing_ok=True)


def start_origin(root: Path, port: int, commit: str, digest: str, app: str, log: Path) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log.open("ab")
    proc = subprocess.Popen(
        [sys.executable, str(SERVE), "--root", str(root), "--port", str(port),
         "--bind", "127.0.0.1", "--expected-commit", commit, "--expected-digest", digest,
         "--app", app],
        stdout=log_handle, stderr=subprocess.STDOUT, text=True,
    )
    # Keep the handle alive for the process lifetime; the child inherits it.
    proc._aift_log_handle = log_handle  # type: ignore[attr-defined]
    return proc


def wait_ready(port: int, commit: str, digest: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read())
                    if data.get("commit") == commit and data.get("digest") == digest:
                        return data
                    last = f"ready payload mismatch: {data}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = str(exc)
        time.sleep(0.1)
    raise RuntimeError(f"candidate not healthy: {last}")


def stop_process(proc: subprocess.Popen | None, grace: float) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def promote(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime)
    app = args.app
    state = state_path(runtime, app)
    bundle = Path(args.bundle).resolve()
    current = read_state(state)

    # Verify the exact candidate before any process starts.
    try:
        release = serve.Release(bundle, args.expected_commit, REPO, args.expected_digest or None)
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
                       runtime / "apps" / app / "candidate.log")
    try:
        health = wait_ready(candidate_port, release.commit, release.digest, args.health_timeout)
    except RuntimeError as exc:
        stop_process(proc, 2)
        log("promote_refused", reason="candidate_unhealthy", error=str(exc))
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
        "previous_port": previous.get("port") if previous else None,
        "previous_pid": old_pid,
        "previous_bundle": previous.get("bundle") if previous else None,
        "previous_commit": previous.get("commit") if previous else None,
        "previous_digest": previous.get("digest") if previous else None,
        "promoted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health,
    }
    # Atomic switch: this is the only moment traffic can move.
    write_state_atomic(state, new_state)
    log("promoted", app=app, port=candidate_port, commit=release.commit,
        digest=release.digest, previous_port=new_state["previous_port"])

    if old_pid:
        time.sleep(args.drain_grace)
        try:
            os.kill(old_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(old_pid, os.WNOHANG)
        except ChildProcessError:
            pass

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
        release = serve.Release(bundle, commit, REPO, expected)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        log("rollback_refused", reason="previous_unverified", error=str(exc))
        return 3

    candidate_port = args.candidate_port or free_port()
    if candidate_port == current.get("port"):
        log("rollback_refused", reason="candidate_port_is_active")
        return 3
    log("rollback_candidate_starting", app=app, port=candidate_port, commit=commit)
    proc = start_origin(bundle, candidate_port, commit, release.digest, app,
                       runtime / "apps" / app / "rollback.log")
    try:
        health = wait_ready(candidate_port, commit, release.digest, args.health_timeout)
    except RuntimeError as exc:
        stop_process(proc, 2)
        log("rollback_refused", reason="candidate_unhealthy", error=str(exc))
        return 4

    new_state = dict(current)
    new_state.update({
        "port": candidate_port,
        "commit": commit,
        "digest": release.digest,
        "bundle": str(bundle),
        "files": release.file_count,
        "pid": proc.pid,
        "rolled_back_from": current.get("commit"),
        "rolled_back_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health,
    })
    write_state_atomic(state, new_state)
    log("rolled_back", app=app, port=candidate_port, commit=commit)
    print(json.dumps({"event": "ROLLED_BACK", "app": app, "port": candidate_port,
                     "commit": commit}, separators=(",", ":")))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Blue/green promote or rollback a static release")
    p.add_argument("--runtime", required=True, type=Path)
    p.add_argument("--app", required=True)
    p.add_argument("--bundle", type=Path)
    p.add_argument("--expected-commit", default="")
    p.add_argument("--expected-digest", default="")
    p.add_argument("--candidate-port", type=int)
    p.add_argument("--health-timeout", type=float, default=30)
    p.add_argument("--drain-grace", type=float, default=2)
    p.add_argument("--rollback", action="store_true")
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
    if args.rollback:
        if args.bundle:
            log("refused", reason="bundle_not_used_with_rollback")
            return 2
        return rollback(args)
    if not args.bundle:
        log("refused", reason="bundle_required")
        return 2
    return promote(args)


if __name__ == "__main__":
    raise SystemExit(main())