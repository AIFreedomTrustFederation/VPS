#!/usr/bin/env python3
"""Create dedicated private lab state, never overwrite a key or print it."""
import os
from pathlib import Path
import re
import secrets
import stat
import sys

REPO = Path(__file__).resolve().parents[2]

def prepare(root):
    root = Path(root)
    if os.getuid() == 0:
        raise ValueError("run as a non-root operator")
    if not root.is_absolute() or root != root.resolve() or root == REPO or REPO in root.parents:
        raise ValueError("use an absolute, non-symlink state root outside the repository")
    if root.exists():
        if not root.is_dir() or root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) != 0o700:
            raise ValueError("existing state root must be owner-only (0700)")
        if set(p.name for p in root.iterdir()) - {"swarm.key", "node-a", "node-b"}:
            raise ValueError("state root must be dedicated to this module")
    else:
        root.mkdir(mode=0o700, parents=False)
    for name in ("node-a", "node-b"):
        p = root / name
        p.mkdir(mode=0o700, exist_ok=True)
        if p.is_symlink() or not p.is_dir() or p.stat().st_uid != os.getuid() or stat.S_IMODE(p.stat().st_mode) != 0o700:
            raise ValueError("unsafe node state directory")
    key = root / "swarm.key"
    if not key.exists() and not key.is_symlink():
        # Never silently replace a key for an initialized repository.
        if any((root / n / "config").exists() for n in ("node-a", "node-b")):
            raise ValueError("existing node repository without source swarm key")
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write("/key/swarm/psk/1.0.0/\n/base16/\n" + secrets.token_hex(32) + "\n")
    if key.is_symlink() or not key.is_file() or key.stat().st_uid != os.getuid() or stat.S_IMODE(key.stat().st_mode) != 0o600:
        raise ValueError("unsafe swarm key")
    if not re.fullmatch(rb"/key/swarm/psk/1\.0\.0/\n/base16/\n[0-9a-f]{64}\n", key.read_bytes()):
        raise ValueError("invalid swarm key format")

if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("usage: prepare.py ABSOLUTE_STATE_ROOT")
        prepare(sys.argv[1])
        print("Private lab state prepared; no services started.")
    except (ValueError, OSError) as exc:
        print("Prepare failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
