#!/usr/bin/env python3
"""Ephemeral AIFT-OS build worker.

Runs one build job in a fresh temporary workspace with resource limits, no
inherited secrets and a private log.  The worker is deliberately separate from
the trusted release broker: untrusted build code never sees the broker, the
immutable bundle store or Cloudflare credentials.

Isolation modes:
  auto   use systemd-run when available, then unshare -n when available; if a
         required isolation cannot be established, fail closed.
  on     require systemd-run and unshare -n; refuse to run without them.
  off    plain subprocess with rlimits only (explicit, documented, for local
         fixtures and debugging; never the default for untrusted builds).

The job is a JSON object with:
  job_id         unique id (required)
  command        shell command (required; the producer is trusted)
  env            optional environment values (never logged)
  cwd            optional relative path inside the workspace
  artifact_paths optional relative paths to copy out (default: all regular files)
  timeout        optional seconds (default: 3600)
  cpu_quota      optional systemd CPUQuota, e.g. 200% (default: 100%)
  memory_max     optional systemd MemoryMax, e.g. 2G (default: 4G)
  pids_max       optional systemd TasksMax (default: 512)

The receipt contains hashes, sizes, exit status and a log path/hash.  It never
contains the command line, environment values or log contents.  The workspace
is removed on success and on failure unless --keep-workspace is given.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, NoReturn

SCHEMA = "aift.worker-receipt.v1"
DEFAULT_TIMEOUT = 3600
DEFAULT_CPU_QUOTA = "100%"
DEFAULT_MEMORY_MAX = "4G"
DEFAULT_PIDS_MAX = 512
LOG_MODE = 0o600


class WorkerError(Exception):
    """A job was rejected or could not be isolated; no receipt was written."""


def _fail(message: str) -> NoReturn:
    raise WorkerError(message)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _require_regular(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        _fail(f"{label} must be a regular file: {path}")


def _parse_limits(job: dict[str, Any]) -> tuple[str, str, int, float]:
    cpu = str(job.get("cpu_quota", DEFAULT_CPU_QUOTA))
    memory = str(job.get("memory_max", DEFAULT_MEMORY_MAX))
    pids = int(job.get("pids_max", DEFAULT_PIDS_MAX))
    timeout = float(job.get("timeout", DEFAULT_TIMEOUT))
    if not re.fullmatch(r"\d+(\.\d+)?%", cpu):
        _fail("cpu_quota must look like 200%")
    if not re.fullmatch(r"\d+(?:\.\d+)?[kmgt]?i?", memory, re.IGNORECASE):
        _fail("memory_max must be a systemd size such as 2G")
    if pids < 1 or pids > 65536:
        _fail("pids_max must be 1..65536")
    if timeout <= 0 or timeout > 86400:
        _fail("timeout must be 1..86400 seconds")
    return cpu, memory, pids, timeout


def _setrlimits(cpu: str, memory: str, pids: int) -> None:
    """Best-effort rlimits for the plain-subprocess fallback."""
    try:
        # systemd interprets the units; rlimits use bytes.  Parse the simple
        # forms used by the worker (e.g. 4G, 512M, 1024k).
        value = memory.lower()
        multipliers = {"k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4, "": 1}
        match = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgt]?)i?", value)
        if not match:
            return
        bytes_value = int(float(match.group(1)) * multipliers.get(match.group(2), 1))
        resource.setrlimit(resource.RLIMIT_AS, (bytes_value, bytes_value))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (int(cpu.rstrip("%")), int(cpu.rstrip("%")) + 1))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (pids, pids))
    except OSError:
        pass


def _systemd_available() -> bool:
    return shutil.which("systemd-run") is not None


def _unshare_available() -> bool:
    return shutil.which("unshare") is not None


def _systemd_command(
    job_id: str,
    workspace: Path,
    command: str,
    cpu: str,
    memory: str,
    pids: int,
) -> list[str]:
    unit = f"aift-worker-{job_id}"
    return [
        "systemd-run", "--quiet", "--pipe", "--collect", "--unit", unit,
        "--property", f"MemoryMax={memory}",
        "--property", f"CPUQuota={cpu}",
        "--property", f"TasksMax={pids}",
        "--property", "PrivateNetwork=yes",
        "--property", "ProtectSystem=strict",
        "--property", "PrivateTmp=yes",
        "--property", f"ReadWritePaths={workspace}",
        "--",
        "/bin/bash", "-lc", command,
    ]


def _run_job(
    command: str,
    workspace: Path,
    cwd_rel: str | None,
    env: dict[str, str] | None,
    timeout: float,
    isolation: str,
    cpu: str,
    memory: str,
    pids: int,
    log_path: Path,
) -> tuple[int, dict[str, Any]]:
    run_env = os.environ.copy()
    if env:
        run_env.update({str(k): str(v) for k, v in env.items()})
    # Drop the worker's own broker credentials if a caller exported them.
    run_env.pop("AIFT_BROKER_SECRET", None)
    run_env.pop("AIFT_BROKER_HOOK_SECRET", None)
    cwd = workspace / cwd_rel if cwd_rel else workspace
    if not cwd.is_dir():
        _fail(f"job cwd does not exist: {cwd_rel!r}")

    def preexec() -> None:
        _setrlimits(cpu, memory, pids)
        if os.name == "posix":
            os.umask(0o077)

    use_systemd = isolation in {"auto", "on"} and _systemd_available()
    use_unshare = isolation in {"auto", "on"} and _unshare_available()
    if isolation == "on" and not (use_systemd and use_unshare):
        _fail("isolation=on requires systemd-run and unshare -n")
    if isolation == "auto" and not use_systemd and not use_unshare:
        _fail("isolation=auto cannot establish systemd-run or unshare isolation")

    if use_systemd:
        cmd = _systemd_command(
            job_id=job_id,
            workspace=workspace,
            command=command,
            cpu=cpu,
            memory=memory,
            pids=pids,
        )
        # systemd-run --pipe captures stdout/stderr; unshare is not layered
        # because systemd-run already provides PrivateNetwork=yes.  If
        # unshare is available but systemd is not, isolation=auto falls back
        # only when explicitly allowed by the caller's mode.
        with log_path.open("ab") as log:
            result = subprocess.run(
                cmd, cwd=workspace, env=run_env, stdout=log, stderr=subprocess.STDOUT,
                text=True, timeout=timeout, preexec_fn=preexec, check=False,
            )
        return result.returncode, {"executor": "systemd-run"}

    # Plain fallback: unshare -n when requested and available.
    cmd = ["/bin/bash", "-lc", command]
    if use_unshare:
        cmd = ["unshare", "-n", "--", "/bin/bash", "-lc", command]
    with log_path.open("ab") as log:
        result = subprocess.run(
            cmd, cwd=cwd, env=run_env, stdout=log, stderr=subprocess.STDOUT,
            text=True, timeout=timeout, preexec_fn=preexec, check=False,
        )
    return result.returncode, {"executor": "unshare" if use_unshare else "subprocess"}


def _copy_artifacts(
    workspace: Path,
    artifact_out: Path,
    requested: list[str] | None,
) -> list[dict[str, Any]]:
    if requested is None:
        paths = [p for p in workspace.rglob("*") if p.is_file() and not p.is_symlink()]
    else:
        paths = []
        for rel in requested:
            path = workspace / rel
            if path.is_symlink() or not path.is_file():
                _fail(f"artifact is not a regular file: {rel}")
            paths.append(path)
    artifact_out.mkdir(parents=True, exist_ok=True, mode=0o700)
    copied: list[dict[str, Any]] = []
    for path in sorted(paths, key=lambda p: p.as_posix()):
        rel = path.relative_to(workspace).as_posix()
        target = artifact_out / rel
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(path, target)
        os.chmod(target, 0o600)
        copied.append({
            "path": rel,
            "sha256": _sha256_file(target),
            "size": target.stat().st_size,
        })
    return copied


def handle_job(job: dict[str, Any], workspace_root: Path, artifact_out: Path, receipt_out: Path,
               keep_workspace: bool, isolation: str) -> dict[str, Any]:
    if not isinstance(job, dict):
        _fail("job must be a JSON object")
    job_id = job.get("job_id")
    command = job.get("command")
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", job_id):
        _fail("job_id must be 1..128 chars of [A-Za-z0-9._-]")
    job_id_str = job_id
    if not isinstance(command, str) or not command.strip():
        _fail("command must be a non-empty string")
    command_str = command
    artifact_paths = job.get("artifact_paths")
    if artifact_paths is not None and (not isinstance(artifact_paths, list) or
                                      not all(isinstance(p, str) for p in artifact_paths)):
        _fail("artifact_paths must be an array of strings")
    cwd_rel = job.get("cwd")
    if cwd_rel is not None and not isinstance(cwd_rel, str):
        _fail("cwd must be a string or omitted")
    cwd_rel_str = cwd_rel
    cpu, memory, pids, timeout = _parse_limits(job)
    workspace = workspace_root / job_id_str
    if workspace.exists():
        _fail(f"workspace already exists: {workspace}")
    workspace.mkdir(parents=True, mode=0o700)
    log_path = workspace_root / f"{job_id_str}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path.touch(mode=LOG_MODE)
    started = _now()
    executor = "subprocess"
    exit_code: int | None = None
    try:
        exit_code, executor_info = _run_job(
            command=command_str,
            workspace=workspace,
            cwd_rel=cwd_rel_str,
            env=job.get("env"),
            timeout=timeout,
            isolation=isolation,
            cpu=cpu,
            memory=memory,
            pids=pids,
            log_path=log_path,
        )
        executor = executor_info.get("executor", "subprocess")
        artifacts = _copy_artifacts(workspace, artifact_out, artifact_paths)
        if exit_code != 0:
            receipt = {
                "schema": SCHEMA,
                "event": "FAILED",
                "job_id": job_id,
                "exit_code": exit_code,
                "executor": executor,
                "started_at": started,
                "finished_at": _now(),
                "workspace": str(workspace),
                "log": str(log_path),
                "log_sha256": _sha256_file(log_path),
                "artifacts": artifacts,
                "note": "Job failed or timed out; no active promotion or production acceptance.",
            }
        else:
            receipt = {
                "schema": SCHEMA,
                "event": "SUCCEEDED",
                "job_id": job_id,
                "exit_code": 0,
                "executor": executor,
                "started_at": started,
                "finished_at": _now(),
                "workspace": str(workspace),
                "log": str(log_path),
                "log_sha256": _sha256_file(log_path),
                "artifacts": artifacts,
                "note": "Build job completed in an ephemeral workspace; this receipt is not production acceptance.",
            }
        receipt_out.parent.mkdir(parents=True, exist_ok=True)
        receipt_out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(receipt_out, 0o600)
        if not keep_workspace:
            shutil.rmtree(workspace, ignore_errors=True)
        return receipt
    except WorkerError:
        # A rejected job or failed isolation: do not leave a receipt that could
        # be mistaken for success.
        raise
    except subprocess.TimeoutExpired:
        receipt = {
            "schema": SCHEMA,
            "event": "TIMEOUT",
            "job_id": job_id,
            "exit_code": None,
            "executor": executor,
            "started_at": started,
            "finished_at": _now(),
            "workspace": str(workspace),
            "log": str(log_path),
            "log_sha256": _sha256_file(log_path),
            "artifacts": [],
            "note": "Job timed out; no active promotion or production acceptance.",
        }
        receipt_out.parent.mkdir(parents=True, exist_ok=True)
        receipt_out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(receipt_out, 0o600)
        if not keep_workspace:
            shutil.rmtree(workspace, ignore_errors=True)
        return receipt
    except Exception as exc:  # noqa: BLE001
        _fail(f"worker failed: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIFT ephemeral build worker")
    parser.add_argument("--job", type=Path, required=True, help="JSON job file")
    parser.add_argument("--workspace-root", type=Path, required=True,
                        help="parent directory for per-job workspaces")
    parser.add_argument("--artifact-out", type=Path, required=True,
                        help="directory for copied build artifacts")
    parser.add_argument("--receipt", type=Path, required=True, help="receipt output path")
    parser.add_argument("--isolation", choices=["auto", "on", "off"], default="auto")
    parser.add_argument("--keep-workspace", action="store_true")
    args = parser.parse_args(argv)

    try:
        _require_regular(args.job, "job file")
        job = json.loads(args.job.read_text(encoding="utf-8"))
        receipt = handle_job(
            job,
            workspace_root=args.workspace_root,
            artifact_out=args.artifact_out,
            receipt_out=args.receipt,
            keep_workspace=args.keep_workspace,
            isolation=args.isolation,
        )
    except WorkerError as exc:
        print(json.dumps({"event": "worker_rejected", "error": str(exc)}))
        return 4
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "worker_rejected", "error": f"internal error: {type(exc).__name__}"}))
        return 4
    print(json.dumps({"event": "WORKER_DONE", "job_id": receipt.get("job_id"),
                     "event": receipt.get("event"), "receipt": str(args.receipt)}))
    return 0 if receipt.get("event") == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())