#!/usr/bin/env python3
"""Plan (and on request create) Mysterion's host as an Incus instance.

Incus is the open source system container and VM manager from the Linux
Containers project (Apache-2.0). This replaces Mysterion's Google Compute
Engine VM with an instance on any Linux machine the Federation controls.

Default is a dry run: it prints the Incus profile and the exact commands as
JSON and changes nothing. --apply runs those commands against the local Incus
daemon. It only ever creates; it never deletes, stops, overwrites an existing
instance or profile, or publishes a port. Nothing is exposed: the Hermes webapp stays on
the instance's loopback, and an HTTPS route (reverse proxy or Tailscale Serve)
remains a separate, approved step.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

SCHEMA = "aift.mysterion.incus-plan/v1"
PROFILE_PREFIX = "aift-mysterion"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$|^[a-z]$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
SIZE_RE = re.compile(r"^[1-9][0-9]{0,4}(MiB|GiB)$")
IMAGE_RE = re.compile(r"^images:[a-z0-9]+/[a-z0-9.]+(/[a-z0-9]+)*$")
NETWORK_RE = re.compile(r"^[a-z][a-z0-9-]{0,14}$")
SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com) "
    r"[A-Za-z0-9+/=]{20,}( [^\n\r]{0,100})?$")
PACKAGES = ["ca-certificates", "curl", "python3", "git", "dbus-user-session", "openssh-server"]


class PlanError(ValueError):
    pass


def _size_gib(value: str) -> float:
    n = int(value[:-3])
    return n / 1024 if value.endswith("MiB") else float(n)


def read_public_key(path: str | None) -> str | None:
    if not path:
        return None
    text = Path(path).read_text(encoding="utf-8").strip()
    if "PRIVATE KEY" in text:
        raise PlanError("refusing a private key; pass the .pub file")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) != 1 or not SSH_KEY_RE.match(lines[0]):
        raise PlanError("expected exactly one OpenSSH public key line")
    return lines[0]


def cloud_config(user: str, public_key: str | None) -> str:
    account = {"name": user, "shell": "/bin/bash", "lock_passwd": True}
    if public_key:
        account["ssh_authorized_keys"] = [public_key]
    body = {
        "users": [account],
        "package_update": True,
        "packages": PACKAGES,
        "ssh_pwauth": False,
        "disable_root": True,
        # Linger keeps the user's systemd manager (and the Hermes gateway) running
        # after logout and across reboots.
        "runcmd": [["loginctl", "enable-linger", user]],
    }
    # JSON is valid YAML, so no YAML library is needed.
    return "#cloud-config\n" + json.dumps(body, indent=2, sort_keys=True) + "\n"


def build_plan(*, name: str = "mysterion", image: str = "images:debian/12/cloud",
               vm: bool = False, cpu: int = 2, memory: str = "4GiB", disk: str = "20GiB",
               user: str = "mysterion", network: str = "incusbr0",
               public_key: str | None = None) -> dict:
    if not NAME_RE.match(name):
        raise PlanError("instance name must be lowercase letters, digits and dashes")
    if not USER_RE.match(user) or user == "root":
        raise PlanError("user must be a regular lowercase account name, not root")
    if not IMAGE_RE.match(image) or not image.endswith("/cloud"):
        raise PlanError("image must be a cloud-init image from the images: remote, e.g. images:debian/12/cloud")
    if not NETWORK_RE.match(network):
        raise PlanError("network name is invalid")
    if not (1 <= int(cpu) <= 64):
        raise PlanError("cpu must be between 1 and 64")
    for label, value, floor in (("memory", memory, 2.0), ("disk", disk, 10.0)):
        if not SIZE_RE.match(value):
            raise PlanError(f"{label} must look like 4GiB or 2048MiB")
        if _size_gib(value) < floor:
            raise PlanError(f"{label} must be at least {floor:g} GiB for Mysterion")

    config = {
        "boot.autostart": "true",
        "limits.cpu": str(int(cpu)),
        "limits.memory": memory,
        "cloud-init.user-data": cloud_config(user, public_key),
    }
    if not vm:
        # A system container runs its own systemd; nesting and privilege stay off.
        config["security.nesting"] = "false"
        config["security.privileged"] = "false"
    profile = {
        "description": "AIFT Mysterion host (Hermes Agent); no published ports",
        "config": config,
        "devices": {
            "root": {"type": "disk", "path": "/", "pool": "default", "size": disk},
            "eth0": {"type": "nic", "name": "eth0", "network": network},
        },
    }
    profile_name = f"{PROFILE_PREFIX}-{name}"
    launch = ["incus", "launch", image, name, "--profile", "default", "--profile", profile_name]
    if vm:
        launch.append("--vm")
    commands = [
        {"argv": ["incus", "profile", "create", profile_name]},
        {"argv": ["incus", "profile", "edit", profile_name], "stdin": "profile"},
        {"argv": launch},
        # A VM's agent takes a while to start; containers answer at once.
        {"argv": ["incus", "exec", name, "--", "true"], "retry": True},
        # cloud-init 23.4+ exits 2 for recoverable warnings (e.g. deprecations).
        {"argv": ["incus", "exec", name, "--", "cloud-init", "status", "--wait"], "ok_codes": [0, 2]},
        {"argv": ["incus", "exec", name, "--", "loginctl", "show-user", user, "-p", "Linger", "--value"],
         "expect_stdout": "yes"},
    ]
    return {"schema": SCHEMA, "instance": name, "user": user, "vm": vm,
            "profile_name": profile_name, "profile": profile, "commands": commands,
            "published_ports": [], "google_cloud_required": False}


Runner = Callable[..., subprocess.CompletedProcess]


def _default_runner(argv, input=None):  # noqa: A002 - mirrors subprocess
    return subprocess.run(argv, input=input, capture_output=True, text=True, check=False)


def apply(plan: dict, runner: Runner = _default_runner, incus: str = "incus",
          sleep: Callable[[float], None] = time.sleep, attempts: int = 60) -> list[dict]:
    """Create the plan's profile and instance. Refuses if either already exists."""
    def call(argv, stdin=None):
        return runner([incus] + argv[1:], input=stdin)

    if call(["incus", "info", plan["instance"]]).returncode == 0:
        raise PlanError(f"instance {plan['instance']} already exists; nothing changed")
    if call(["incus", "profile", "show", plan["profile_name"]]).returncode == 0:
        # Editing a profile changes every instance that uses it, so never reuse one.
        raise PlanError(f"profile {plan['profile_name']} already exists; nothing changed")
    log = []
    profile_text = json.dumps(plan["profile"], indent=2, sort_keys=True) + "\n"
    for step in plan["commands"]:
        stdin = profile_text if step.get("stdin") == "profile" else None
        tries = max(1, attempts) if step.get("retry") else 1
        ok = set(step.get("ok_codes", [0]))
        for attempt in range(tries):
            p = call(step["argv"], stdin)
            if p.returncode in ok or attempt == tries - 1:
                break
            sleep(2)
        log.append({"argv": step["argv"], "returncode": p.returncode})
        if p.returncode not in ok:
            raise PlanError(f"step failed: {' '.join(step['argv'])}: {(p.stderr or '').strip()[:300]}")
        want = step.get("expect_stdout")
        if want is not None and (p.stdout or "").strip() != want:
            raise PlanError(f"step did not report {want!r}: {' '.join(step['argv'])}")
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--name", default="mysterion")
    ap.add_argument("--image", default="images:debian/12/cloud")
    ap.add_argument("--vm", action="store_true", help="full VM instead of a system container")
    ap.add_argument("--cpu", type=int, default=2)
    ap.add_argument("--memory", default="4GiB")
    ap.add_argument("--disk", default="20GiB")
    ap.add_argument("--user", default="mysterion")
    ap.add_argument("--network", default="incusbr0")
    ap.add_argument("--ssh-public-key", help="path to an OpenSSH .pub file for the user")
    ap.add_argument("--apply", action="store_true", help="create the instance (default: print the plan)")
    args = ap.parse_args(argv)
    try:
        plan = build_plan(name=args.name, image=args.image, vm=args.vm, cpu=args.cpu,
                          memory=args.memory, disk=args.disk, user=args.user,
                          network=args.network, public_key=read_public_key(args.ssh_public_key))
        if not args.apply:
            print(json.dumps(plan, indent=2))
            return 0
        print(json.dumps({"schema": SCHEMA, "applied": apply(plan)}, indent=2))
        return 0
    except (PlanError, OSError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
