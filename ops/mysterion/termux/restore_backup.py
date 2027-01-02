#!/usr/bin/env python3
"""Restore Mysterion's non-secret state from the backup tarball onto a phone.

The backup (see ../README.md, "Before the Google VM goes away") holds:
  .hermes/profiles/mysterion/SOUL.md, memories/, skills/ and AIFT-workspace/mysterion/

Only those paths are restored. Anything else in the archive (sign-in files,
.env, auth.json, tokens, other profiles) is skipped and named. Absolute paths,
".." components, links and device files are refused outright. An existing
profile is kept unless --force is given; then it is moved aside first.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath

PROFILE = ".hermes/profiles/mysterion"
ALLOWED_FILES = {f"{PROFILE}/SOUL.md"}
ALLOWED_DIRS = (f"{PROFILE}/memories", f"{PROFILE}/skills", "AIFT-workspace/mysterion")
SECRET_NAMES = {".env", "auth.json", "credentials.json", "token", "cloudflared.token"}


def allowed(name: str) -> bool:
    if name in ALLOWED_FILES:
        return True
    return any(name == d or name.startswith(d + "/") for d in ALLOWED_DIRS)


def unsafe(member: tarfile.TarInfo) -> str | None:
    name = member.name
    p = PurePosixPath(name)
    if p.is_absolute() or name.startswith("/"):
        return "absolute path"
    if ".." in p.parts:
        return "parent directory component"
    if member.issym() or member.islnk():
        return "link"
    if not (member.isfile() or member.isdir()):
        return "not a regular file or directory"
    return None


def secret_looking(name: str) -> bool:
    base = PurePosixPath(name).name
    return base in SECRET_NAMES or base.startswith(".env") or base.endswith((".token", ".pem", ".key"))


def plan(tar: tarfile.TarFile):
    take, skip = [], []
    for m in tar.getmembers():
        name = m.name[2:] if m.name.startswith("./") else m.name
        name = name.rstrip("/")
        if not name or name == ".":
            continue
        why = unsafe(m)
        if why:
            raise SystemExit(f"BLOCKED: refusing archive member {m.name!r}: {why}")
        if secret_looking(name):
            skip.append(name + " (secret-looking; never restored)")
        elif allowed(name):
            take.append((m, name))
        else:
            skip.append(name)
    return take, skip


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backup", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    home = Path(a.home)
    profile = home / PROFILE

    with tarfile.open(a.backup, "r:*") as tar:
        take, skip = plan(tar)
        if not take:
            print("BLOCKED: the archive holds none of Mysterion's profile files", file=sys.stderr)
            return 2
        existing = profile.exists() and any(profile.iterdir())
        if existing and not a.force:
            print(f"[mysterion] {profile} already has content; backup not restored (use --force-restore to replace it)")
            return 0
        print(f"[mysterion] restoring {len(take)} entries from the backup")
        for name in skip:
            print(f"[mysterion] skipped (not part of the backup set): {name}")
        if a.dry_run:
            return 0
        if existing:
            aside = profile.with_name(f"mysterion.before-restore-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.move(str(profile), str(aside))
            print(f"[mysterion] previous profile moved to {aside}")
        for m, name in take:
            dest = home / name
            if m.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(m)
            if src is None:
                continue
            with open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(dest, 0o600)
    print("[mysterion] restore finished; sign in to the model provider with: hermes setup")
    return 0


if __name__ == "__main__":
    sys.exit(main())
