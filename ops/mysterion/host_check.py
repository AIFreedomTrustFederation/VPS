#!/usr/bin/env python3
"""Read-only check that a Linux host can run Mysterion (Hermes Agent profile).

Mysterion's commissioning script (aift-mysterion-genesis.sh) needs a persistent
Linux account with a systemd user session, so that the Hermes gateway survives
logout and reboot, plus curl and python3. This check confirms those needs on any
host, so Mysterion no longer depends on a Google Compute Engine VM.

It changes nothing: no installs, no writes, no services started, no network
calls. The JSON it prints names no user, path, host name or address, so it can
be pasted into a ledger comment.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import platform
import pwd
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable

SCHEMA = "aift.mysterion.host-check/v1"
GIB = 1024 ** 3
WEBAPP_PORT = 9120
REQUIRED_TOOLS = ("curl", "python3", "systemctl")
OPTIONAL_TOOLS = ("loginctl", "hermes", "git", "tailscale", "rclone", "gh")


def _run(argv: list[str]) -> tuple[int, str]:
    env = dict(os.environ)
    # runuser/su/cron often leave this unset; the lingering manager lives here.
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False, env=env)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def _account_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER") or ""


def _meminfo_total() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _disk_free(path: str) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _port_state(port: int) -> str:
    """'in-use' if something accepts, 'free' only on a clear refusal, else 'unknown'."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(1)
        rc = s.connect_ex(("127.0.0.1", port))
    except OSError:
        return "unknown"
    finally:
        s.close()
    if rc == 0:
        return "in-use"
    return "free" if rc == errno.ECONNREFUSED else "unknown"


@dataclass
class Deps:
    system: Callable[[], str] = platform.system
    env: dict = field(default_factory=lambda: dict(os.environ))
    uid: Callable[[], int] = os.getuid
    user: Callable[[], str] = lambda: _account_name()
    which: Callable[[str], str | None] = shutil.which
    run: Callable[[list[str]], tuple[int, str]] = _run
    mem_total: Callable[[], int | None] = _meminfo_total
    disk_free: Callable[[str], int | None] = _disk_free
    port_state: Callable[[int], str] = _port_state


def check(deps: Deps | None = None, *, min_memory_gib: float = 2.0,
          min_disk_gib: float = 10.0, port_in_use_is_hermes: bool = False) -> dict:
    d = deps or Deps()
    checks: list[dict] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    env = d.env
    termux = bool(env.get("TERMUX_VERSION")) or "com.termux" in str(env.get("PREFIX", ""))
    system = d.system()
    if system != "Linux":
        add("linux", "fail", f"needs Linux, found {system or 'unknown'}")
    elif termux:
        add("linux", "fail", "Termux has no systemd user session; use a persistent Linux host or Incus instance")
    else:
        add("linux", "pass", "persistent Linux host")

    add("non-root", "fail" if d.uid() == 0 else "pass",
        "run as the regular Mysterion account, not root" if d.uid() == 0 else "regular account")

    for tool in REQUIRED_TOOLS:
        found = d.which(tool) is not None
        add(f"tool:{tool}", "pass" if found else "fail", "present" if found else "missing")
    optional = {t: d.which(t) is not None for t in OPTIONAL_TOOLS}

    if d.which("systemctl"):
        rc, _ = d.run(["systemctl", "--user", "show-environment"])
        add("systemd-user", "pass" if rc == 0 else "fail",
            "user session reachable" if rc == 0 else "no systemd user session; gateway would stop on logout")
    else:
        add("systemd-user", "fail", "systemctl missing")

    user = d.user()
    if optional["loginctl"] and user:
        rc, out = d.run(["loginctl", "show-user", user, "-p", "Linger", "--value"])
        linger = rc == 0 and out == "yes"
        add("linger", "pass" if linger else "fail",
            "enabled" if linger else "not enabled; run: sudo loginctl enable-linger <user>")
    else:
        add("linger", "fail", "cannot verify linger (loginctl or user unknown)")

    mem = d.mem_total()
    if mem is None:
        add("memory", "warn", "could not read total memory")
    else:
        ok = mem >= min_memory_gib * GIB
        add("memory", "pass" if ok else "fail",
            f"{mem / GIB:.1f} GiB total (needs {min_memory_gib:g} GiB)")

    free = d.disk_free(env.get("HOME") or "/")
    if free is None:
        add("disk", "warn", "could not read free disk in the home directory")
    else:
        ok = free >= min_disk_gib * GIB
        add("disk", "pass" if ok else "fail",
            f"{free / GIB:.1f} GiB free in home (needs {min_disk_gib:g} GiB)")

    state = d.port_state(WEBAPP_PORT)
    if state == "free":
        add("webapp-port", "pass", f"127.0.0.1:{WEBAPP_PORT} free")
    elif state == "in-use" and port_in_use_is_hermes:
        # Only the operator can say who owns the listener; a hermes binary on PATH proves nothing.
        add("webapp-port", "warn", f"127.0.0.1:{WEBAPP_PORT} in use; operator states it is Hermes")
    elif state == "in-use":
        add("webapp-port", "fail",
            f"127.0.0.1:{WEBAPP_PORT} in use; if that is Hermes, rerun with --port-in-use-is-hermes")
    else:
        add("webapp-port", "fail", f"could not tell whether 127.0.0.1:{WEBAPP_PORT} is free")

    ready = all(c["status"] != "fail" for c in checks)
    return {
        "schema": SCHEMA,
        "ready": ready,
        "checks": checks,
        "optional_tools": optional,
        "google_cloud_required": False,
        "note": "Read-only. Mobile sign-in, HTTPS route and live inference need their own acceptance.",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--min-memory-gib", type=float, default=2.0)
    ap.add_argument("--min-disk-gib", type=float, default=10.0)
    ap.add_argument("--port-in-use-is-hermes", action="store_true",
                    help="you have confirmed the listener on 127.0.0.1:9120 is Hermes")
    args = ap.parse_args(argv)
    result = check(min_memory_gib=args.min_memory_gib, min_disk_gib=args.min_disk_gib,
                   port_in_use_is_hermes=args.port_in_use_is_hermes)
    print(json.dumps(result, indent=2))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
