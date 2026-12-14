#!/usr/bin/env python3
"""Ephemeral AIFT-OS build worker.

Runs one build job in a fresh temporary workspace with resource limits, no
inherited secrets and a private log.  The worker is deliberately separate from
the trusted release broker: untrusted build code never sees the broker, the
immutable bundle store or Cloudflare credentials.

Isolation modes:
  auto   require the same systemd execution boundary as on; fail closed otherwise.
  on     require systemd-run and unshare availability and a non-root worker;
         actual host isolation must be independently commissioned.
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
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import stat
from pathlib import Path
from typing import Any, NoReturn, Callable

SCHEMA = "aift.worker-receipt.v1"
DEFAULT_TIMEOUT = 3600
DEFAULT_CPU_QUOTA = "100%"
DEFAULT_MEMORY_MAX = "4G"
DEFAULT_PIDS_MAX = 512
LOG_MODE = 0o600
JOB_ENV_ALLOWLIST = frozenset({"CI", "SOURCE_DATE_EPOCH"})


class WorkerError(Exception):
    """A job was rejected or could not be isolated; no receipt was written."""


class WorkerInterrupted(Exception):
    """A shutdown signal interrupted execution."""


class CleanupUnconfirmed(WorkerError):
    """Do not remove a workspace when a systemd workload may still be active."""


class Shutdown:
    """CLI signal gate: after confirmed execution, finish one terminal outcome.

    Signals during execution/stop still interrupt. Once finalization starts,
    defer SIGINT/SIGTERM until the CLI returns its committed receipt outcome.
    SIGKILL, host loss and I/O failures remain operator recovery cases.
    """
    def __init__(self):
        self.finalizing = False

    def begin_finalization(self):
        self.finalizing = True

    def interrupt(self, signum: int, frame: Any) -> None:
        if not self.finalizing:
            raise WorkerInterrupted(f"signal {signum}")


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    """Publish an owner-private receipt atomically, without replacing old evidence."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise CleanupUnconfirmed("receipt linked but durability unconfirmed; reconcile retained workspace") from exc
    finally:
        Path(temp).unlink(missing_ok=True)


def _stop_process_group(proc: subprocess.Popen) -> None:
    # The fixture is not a sandbox; kill its process group even after the
    # foreground shell has exited. Daemons that escape the group are outside
    # this mode's guarantees. Production requires cgroup-level supervision.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def _stop_systemd_unit(unit: str, env: dict[str, str]) -> None:
    # A terminated systemd-run client is not proof that its service stopped.
    # Refuse cleanup/receipt on uncertain stop, retaining workspace for recovery.
    try:
        result = subprocess.run(["systemctl", "stop", unit + ".service"],
                                env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=20, check=False)
        if result.returncode != 0:
            raise CleanupUnconfirmed("systemd stop was not confirmed; reconcile retained workspace")
    except (OSError, subprocess.TimeoutExpired, WorkerInterrupted, KeyboardInterrupt) as exc:
        raise CleanupUnconfirmed("systemd stop was not confirmed; reconcile retained workspace") from exc


def _terminal_systemd_result(unit: str, env: dict[str, str]) -> str | None:
    """Read a retained failed unit before stopping/collecting it."""
    try:
        result = subprocess.run(
            ["systemctl", "show", unit + ".service",
             "--property=LoadState,ActiveState,SubState,Result,MainPID,ControlPID"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=10, check=False,
        )
        if result.returncode != 0:
            return None
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if (fields.get("LoadState") != "loaded" or fields.get("ActiveState") not in {"failed", "inactive"}
                or fields.get("MainPID") != "0" or fields.get("ControlPID") != "0"):
            return None
        outcome = fields.get("Result")
        return outcome if outcome in {"timeout", "exit-code", "signal", "core-dump", "oom-kill",
                                       "resources", "watchdog", "start-limit-hit", "protocol"} else None
    except (OSError, subprocess.TimeoutExpired):
        return None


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


def _contained(root: Path, relative: str) -> Path:
    """Reject absolute paths, parent traversal and symlink components."""
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or "\x00" in relative:
        _fail("path must remain within the assigned workspace")
    if root.is_symlink() or not root.is_dir():
        _fail("workspace root must be a real directory")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            _fail("symlink components are not permitted")
    if not current.resolve().is_relative_to(root.resolve()):
        _fail("path must remain within the assigned workspace")
    return current


def _job_environment(workspace: Path, supplied: dict[str, str] | None) -> dict[str, str]:
    """Construct a fresh environment; do not inherit host credentials."""
    result = {"PATH": os.defpath, "HOME": str(workspace.resolve()),
              "TMPDIR": str(workspace.resolve()), "LANG": "C.UTF-8"}
    if supplied is not None:
        if not isinstance(supplied, dict) or any(
            key not in JOB_ENV_ALLOWLIST or not isinstance(value, str) or "\x00" in value
            for key, value in supplied.items()
        ):
            _fail("job environment contains an unauthorized variable or value")
        result.update(supplied)
    return result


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
    if not math.isfinite(timeout) or timeout < 1 or timeout > 86400:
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
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> list[str]:
    unit = f"aift-worker-{job_id}"
    return [
        "systemd-run", "--quiet", "--pipe", "--wait", "--expand-environment=no", "--unit", unit,
        "--property", f"RuntimeMaxSec={math.ceil(timeout)}s",
        "--property", "TimeoutStopSec=5s",
        "--property", "KillMode=control-group",
        "--property", "SendSIGKILL=yes",
        "--property", "Restart=no",
        "--property", f"MemoryMax={memory}",
        "--property", f"CPUQuota={cpu}",
        "--property", f"TasksMax={pids}",
        "--property", f"User={os.geteuid()}",
        "--property", f"Group={os.getegid()}",
        "--property", f"WorkingDirectory={cwd}",
        "--property", "NoNewPrivileges=yes",
        "--property", "PrivateNetwork=yes",
        "--property", "ProtectSystem=strict",
        "--property", "ProtectHome=yes",
        "--property", "PrivateDevices=yes",
        "--property", "ProtectKernelTunables=yes",
        "--property", "ProtectKernelModules=yes",
        "--property", "ProtectControlGroups=yes",
        "--property", "RestrictSUIDSGID=yes",
        "--property", "CapabilityBoundingSet=",
        "--property", "PrivateTmp=yes",
        "--property", f"ReadWritePaths={workspace}",
        "--",
        "/usr/bin/env", "-i", *[f"{k}={v}" for k, v in env.items()],
        "/bin/bash", "--noprofile", "--norc", "-c", command,
    ]


def _run_job(
    job_id: str,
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
    run_env = _job_environment(workspace, env)
    cwd = _contained(workspace, cwd_rel or ".")
    if not cwd.is_dir():
        _fail(f"job cwd does not exist: {cwd_rel!r}")

    def preexec() -> None:
        _setrlimits(cpu, memory, pids)
        if os.name == "posix":
            os.umask(0o077)

    use_systemd = isolation in {"auto", "on"} and _systemd_available()
    use_unshare = isolation in {"auto", "on"} and _unshare_available()
    if isolation != "off":
        if not (use_systemd and use_unshare):
            _fail("isolated execution requires systemd-run and unshare availability")
        if os.geteuid() == 0:
            _fail("isolated jobs must use a dedicated non-root worker account")

    if use_systemd:
        # systemd property values are parsed; ambiguous paths are not accepted.
        workspace = workspace.resolve()
        cwd = cwd.resolve()
        if any(c == chr(39) or c.isspace() or c in '"\\:%' for c in str(workspace) + str(cwd)):
            _fail("isolated workspace path contains unsupported property characters")
        cmd = _systemd_command(
            job_id=job_id,
            workspace=workspace,
            command=command,
            cpu=cpu,
            memory=memory,
            pids=pids,
            cwd=cwd,
            env=run_env,
            timeout=timeout,
        )
        # The service deadline and cgroup kill policy survive client loss.
        # PrivateTmp/ProtectHome require a commissioned dedicated workspace
        # outside hidden home/tmp mounts, e.g. under /var/lib on the worker.
        try:
            with log_path.open("ab") as log:
                result = subprocess.run(
                    cmd, cwd=workspace, env=run_env, stdout=log, stderr=subprocess.STDOUT,
                    text=True, timeout=timeout + 15, check=False,
                )
        except (subprocess.TimeoutExpired, WorkerInterrupted, KeyboardInterrupt, OSError):
            _stop_systemd_unit(f"aift-worker-{job_id}", run_env)
            raise
        # The job ID is reserved by its exclusive log before launch. A nonzero
        # wait-client result alone cannot prove this service has stopped.
        if result.returncode != 0:
            unit = f"aift-worker-{job_id}"
            # Failed units are retained by default (no --collect) so Result
            # remains observable. Stop even if observation is interrupted.
            try:
                outcome = _terminal_systemd_result(unit, run_env)
            finally:
                _stop_systemd_unit(unit, run_env)
            if outcome is None:
                raise CleanupUnconfirmed("terminal systemd result unconfirmed; reconcile retained workspace")
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
        return result.returncode, {"executor": "systemd-run"}

    # Explicit fixture mode only; not a security boundary.
    cmd = ["/bin/bash", "--noprofile", "--norc", "-c", command]
    with log_path.open("ab") as log:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=run_env, stdout=log, stderr=subprocess.STDOUT,
            text=True, start_new_session=True, preexec_fn=preexec,
        )
        try:
            code = proc.wait(timeout=timeout)
        finally:
            _stop_process_group(proc)
    return code, {"executor": "subprocess"}


def _copy_artifacts(
    workspace: Path,
    artifact_out: Path,
    requested: list[str] | None,
    receipt_out: Path | None = None,
) -> list[dict[str, Any]]:
    if requested is None:
        paths = []
        for entry in workspace.rglob("*"):
            path = _contained(workspace, entry.relative_to(workspace).as_posix())
            if path.is_file():
                paths.append(path)
            elif not path.is_dir():
                _fail("artifact tree contains a non-regular file")
    else:
        paths = []
        for rel in requested:
            path = _contained(workspace, rel)
            if path.is_symlink() or not path.is_file():
                _fail(f"artifact is not a regular file: {rel}")
            paths.append(path)
    artifact_out.mkdir(parents=True, exist_ok=True, mode=0o700)
    if artifact_out.is_symlink():
        _fail("artifact output root must not be a symlink")
    if artifact_out.stat().st_uid != os.geteuid() or artifact_out.stat().st_mode & 0o022:
        _fail("artifact output must be operator-owned and not writable by other users")
    planned = []
    seen = set()
    for path in sorted(paths, key=lambda p: p.as_posix()):
        rel = path.relative_to(workspace).as_posix()
        if rel in seen:
            _fail("duplicate artifact path")
        seen.add(rel)
        target = _contained(artifact_out, rel)
        if receipt_out is not None:
            resolved, receipt = target.resolve(), receipt_out.resolve()
            if resolved == receipt or resolved.is_relative_to(receipt) or receipt.is_relative_to(resolved):
                _fail("artifact path conflicts with terminal receipt")
        if os.path.lexists(target):
            _fail("artifact output already exists")
        planned.append((path, rel, target))
    copied: list[dict[str, Any]] = []
    created = []
    # Copy all bytes privately before publishing any no-replace links.
    # Output ancestry and isolation from other writers must be commissioned.
    with tempfile.TemporaryDirectory(prefix=".artifact-stage-", dir=artifact_out) as temp:
        stage = Path(temp)
        for i, (path, rel, target) in enumerate(planned):
            source_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(source_fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    _fail("artifact source is not a regular file")
                item = stage / str(i)
                with item.open("xb") as destination:
                    os.fchmod(destination.fileno(), 0o600)
                    shutil.copyfileobj(source, destination)
                    destination.flush()
                    os.fsync(destination.fileno())
            copied.append({"path": rel, "sha256": _sha256_file(item),
                           "size": item.stat().st_size})
        try:
            for i, (path, rel, target) in enumerate(planned):
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target = _contained(artifact_out, rel)
                item = stage / str(i)
                info = item.stat()
                # Register intended link before creation; rollback only our inode.
                created.append((target, info.st_dev, info.st_ino))
                os.link(item, target, follow_symlinks=False)
        except BaseException:
            try:
                for target, dev, ino in reversed(created):
                    try:
                        info = target.lstat()
                    except FileNotFoundError:
                        continue
                    if (info.st_dev, info.st_ino) == (dev, ino):
                        target.unlink()
            except (OSError, WorkerInterrupted, KeyboardInterrupt) as exc:
                raise CleanupUnconfirmed("artifact rollback unconfirmed; reconcile retained workspace") from exc
            raise
    return copied


def handle_job(job: dict[str, Any], workspace_root: Path, artifact_out: Path, receipt_out: Path,
               keep_workspace: bool, isolation: str,
               begin_finalization: Callable[[], None] = lambda: None) -> dict[str, Any]:
    if not isinstance(job, dict):
        _fail("job must be a JSON object")
    job_id = job.get("job_id")
    command = job.get("command")
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", job_id):
        _fail("job_id must be 1..128 chars of [A-Za-z0-9._-]")
    if job_id in {".", ".."}:
        _fail("job_id cannot designate the workspace root or parent")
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
    if receipt_out.exists() or receipt_out.is_symlink():
        _fail("receipt already exists; refusing to replace execution evidence")
    workspace_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if workspace_root.is_symlink() or workspace_root.stat().st_mode & 0o077:
        _fail("workspace root must be owner-private")
    workspace = workspace_root / job_id_str
    if workspace.exists():
        _fail(f"workspace already exists: {workspace}")
    # Reserve the job identity before starting; retained log prevents silent replay.
    log_path = workspace_root / f"{job_id_str}.log"
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, LOG_MODE)
    os.close(fd)
    workspace.mkdir(mode=0o700)
    started = _now()
    executor = "subprocess" if isolation == "off" else "systemd-run"
    exit_code: int | None = None
    retain_for_recovery = False
    try:
        exit_code, executor_info = _run_job(
            job_id=job_id_str,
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
        # The workload has returned (or its stop has been confirmed).
        # Defer CLI signals across export, receipt commit, cleanup and reporting.
        begin_finalization()
        executor = executor_info.get("executor", "subprocess")
        # Failed jobs do not export artifacts to the accepted output area.
        artifacts = _copy_artifacts(workspace, artifact_out, artifact_paths, receipt_out) if exit_code == 0 else []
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
        _write_receipt(receipt_out, receipt)
        return receipt
    except CleanupUnconfirmed:
        retain_for_recovery = True
        raise
    except WorkerError:
        raise
    except (subprocess.TimeoutExpired, WorkerInterrupted, KeyboardInterrupt) as exc:
        begin_finalization()
        receipt = {
            "schema": SCHEMA,
            "event": "TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired) else "INTERRUPTED",
            "job_id": job_id,
            "exit_code": None,
            "executor": executor,
            "started_at": started,
            "finished_at": _now(),
            "workspace": str(workspace),
            "log": str(log_path),
            "log_sha256": _sha256_file(log_path),
            "artifacts": [],
            "note": "Job timed out or was interrupted; no active promotion or production acceptance.",
        }
        try:
            _write_receipt(receipt_out, receipt)
        except CleanupUnconfirmed:
            retain_for_recovery = True
            raise
        return receipt
    except Exception as exc:  # noqa: BLE001
        _fail(f"worker failed: {type(exc).__name__}: {exc}")
    finally:
        if not keep_workspace and not retain_for_recovery:
            shutil.rmtree(workspace, ignore_errors=True)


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
    shutdown = Shutdown()
    signal.signal(signal.SIGTERM, shutdown.interrupt)
    signal.signal(signal.SIGINT, shutdown.interrupt)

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
            begin_finalization=shutdown.begin_finalization,
        )
    except WorkerError as exc:
        print(json.dumps({"event": "worker_rejected", "error": str(exc)}))
        return 4
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "worker_rejected", "error": f"internal error: {type(exc).__name__}"}))
        return 4
    print(json.dumps({"kind": "WORKER_DONE", "job_id": receipt.get("job_id"),
                     "event": receipt.get("event"), "receipt": str(args.receipt)}))
    return 0 if receipt.get("event") == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())