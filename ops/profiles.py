#!/usr/bin/env python3
"""Native service profiles: validate, start, status, stop without Docker.

Each implemented unit is a long-running process supervised by PID files and
health checks. Modules not implemented here are reported as unavailable, never
started or claimed healthy. This is the Docker-unavailable path required by the
directive (e.g. Termux or a host without dockerd).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / "profiles.json"
RUNTIME = ROOT / "runtime"
UNIT_COMMANDS = {
    "cortex-serve": [sys.executable, str(ROOT / "cortex" / "serve.py")],
    "gateway": [sys.executable, str(ROOT / "gateway" / "gateway.py")],
    "object-storage": [sys.executable, str(ROOT / "storage" / "objects.py")],
}


def load_profiles() -> dict:
    return json.loads(PROFILES.read_text(encoding="utf-8"))


def unit_ports(unit: str) -> dict[str, int]:
    # Fixed, documented per-profile ports for local acceptance; production uses
    # the gateway's active.json and must not collide with operational services.
    return {
        "cortex-serve": int(os.environ.get("AIFT_CORTEX_PORT", "8081")),
        "gateway": int(os.environ.get("AIFT_GATEWAY_PORT", "8080")),
        "object-storage": int(os.environ.get("AIFT_STORAGE_PORT", "8090")),
    }


def health(name: str, port: int) -> bool:
    path = "/gateway-healthz" if name == "gateway" else "/healthz"
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def start_unit(name: str, port: int, extra: list[str]) -> subprocess.Popen | None:
    runtime_dir = RUNTIME / name
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if health(name, port):
        return None
    cmd = UNIT_COMMANDS[name] + extra + ["--port", str(port)]
    if name == "cortex-serve":
        cmd += ["--root", os.environ.get("AIFT_SERVE_ROOT", "/tmp/aift-store"),
                "--expected-commit", os.environ.get("AIFT_CORTEX_COMMIT", "0" * 40),
                "--expected-digest", os.environ.get("AIFT_CORTEX_DIGEST", "0" * 64)]
    if name == "object-storage":
        cmd += ["--root", os.environ.get("AIFT_STORAGE_ROOT", str(RUNTIME / "storage")),
                "--node-id", os.environ.get("AIFT_STORAGE_NODE", "node-local"),
                "--tenants", os.environ.get("AIFT_TENANTS_FILE", str(RUNTIME / "tenants.json")),
                "--master-secret-file", os.environ.get("AIFT_MASTER_SECRET", str(RUNTIME / ".master"))]
    log = (runtime_dir / "log").open("ab")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    (runtime_dir / "pid").write_text(str(proc.pid))
    return proc


def stop_unit(name: str) -> None:
    pid_file = RUNTIME / name / "pid"
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text())
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass
    pid_file.unlink(missing_ok=True)


def status(profile: str) -> dict:
    config = load_profiles()["profiles"][profile]
    result = {}
    for unit in config.get("auto_start", []):
        port = unit_ports(unit).get(unit, 0)
        result[unit] = {"port": port, "healthy": health(unit, port) if port else False,
                        "implemented": unit in UNIT_COMMANDS}
    return {"profile": profile, "units": result,
            "declared_but_not_implemented": sorted(set(config.get("modules", [])) - set(UNIT_COMMANDS))}


def main() -> int:
    parser = argparse.ArgumentParser(description="Federation native service profiles")
    parser.add_argument("action", choices=["validate", "start", "status", "stop"])
    parser.add_argument("--profile", default="production")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    config = load_profiles()
    if args.action == "validate":
        if args.profile not in config["profiles"]:
            sys.stderr.write(json.dumps({"event": "unknown_profile", "profile": args.profile}) + "\n")
            return 2
        print(json.dumps({"event": "VALID", "profile": args.profile,
                         "modules": config["profiles"][args.profile]["modules"]},
                        indent=2))
        return 0
    if args.action == "status":
        print(json.dumps(status(args.profile), indent=2))
        return 0
    if args.action == "stop":
        stop_unit(args.profile)
        print(json.dumps({"event": "stopped", "profile": args.profile}))
        return 0
    # start: map profile to units, start implemented units on their ports.
    units = config["profiles"][args.profile]["auto_start"]
    started = []
    for unit in units:
        if unit not in UNIT_COMMANDS:
            continue
        port = unit_ports(unit).get(unit, 0)
        proc = start_unit(unit, port, [])
        if proc is not None:
            started.append({"unit": unit, "pid": proc.pid, "port": port})
    # Wait briefly for health.
    deadline = time.time() + 10
    pending = list(started)
    while pending and time.time() < deadline:
        pending = [item for item in pending if not health(item["unit"], item["port"])]
        time.sleep(0.2)
    print(json.dumps({"event": "STARTED", "profile": args.profile, "started": started,
                     "still_stopping": pending}, indent=2))
    return 0 if not pending else 1


if __name__ == "__main__":
    raise SystemExit(main())