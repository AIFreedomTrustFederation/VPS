#!/usr/bin/env python3
"""Restore Mysterion's non-secret state from the backup tarball onto a phone.

The backup (see ../README.md, "Before the Google VM goes away") holds:
  .hermes/profiles/mysterion/SOUL.md, memories/, skills/ and AIFT-workspace/mysterion/

Only those paths are restored, in place: config.yaml, .env, auth.json and
everything else already in the profile stay where they are, so the phone keeps
its provider settings and sign-in. Anything else in the archive is skipped and
named. Absolute paths, ".." components, links and device files are refused.

A freshly created profile (no memories yet) is restored without --force; a
profile that already holds memories needs --force. Either way, any existing
copy of a restored path is first moved aside under --aside (outside
~/.hermes/profiles, so Hermes never sees it as a second agent), not deleted.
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


def has_memories(profile: Path) -> bool:
    mem = profile / "memories"
    return mem.is_dir() and any(p.is_file() and p.stat().st_size > 0 for p in mem.rglob("*"))


def top_level(name: str) -> str:
    if name in ALLOWED_FILES:
        return name
    return next(d for d in ALLOWED_DIRS if name == d or name.startswith(d + "/"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backup", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--aside", help="where existing copies go (default: <home>/.aift-mysterion/before-restore)")
    ap.add_argument("--force", action="store_true", help="restore over a profile that already has memories")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    home = Path(a.home)
    profile = home / PROFILE
    aside_root = Path(a.aside) if a.aside else home / ".aift-mysterion" / "before-restore"

    with tarfile.open(a.backup, "r:*") as tar:
        take, skip = plan(tar)
        if not take:
            print("BLOCKED: the archive holds none of Mysterion's profile files", file=sys.stderr)
            return 2
        if has_memories(profile) and not a.force:
            print(f"[mysterion] {profile} already has memories; backup not restored "
                  "(use --force-restore to replace SOUL.md, memories, skills and the workspace)")
            return 0
        print(f"[mysterion] restoring {len(take)} entries from the backup")
        for name in skip:
            print(f"[mysterion] skipped (not part of the backup set): {name}")
        if a.dry_run:
            return 0
        tops = sorted({top_level(n) for _, n in take})
        # Check every parent before moving anything, so a refusal never stops halfway.
        for top in tops:
            for parent in (home / top).parents:
                if parent == home or home not in parent.parents:
                    break
                if parent.is_symlink():
                    print(f"BLOCKED: {parent} is a link; nothing restored", file=sys.stderr)
                    return 2
        # Move aside only the paths this restore replaces, into a folder of its own.
        stamp = time.strftime("%Y%m%d-%H%M%S")
        aside_root.mkdir(parents=True, exist_ok=True)
        for n in range(1000):
            aside = aside_root / (stamp if n == 0 else f"{stamp}-{n}")
            try:
                aside.mkdir()
                break
            except FileExistsError:
                continue
        else:
            print("BLOCKED: could not make a folder for the previous copies", file=sys.stderr)
            return 2
        for top in tops:
            cur = home / top
            if cur.exists() or cur.is_symlink():
                dest = aside / top
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(cur), str(dest))
                print(f"[mysterion] previous {top} moved to {dest}")
        for m, name in take:
            dest = home / name
            # Never write through a link planted in the tree.
            for parent in [dest, *dest.parents]:
                if parent == home:
                    break
                if parent.is_symlink():
                    raise SystemExit(f"BLOCKED: {parent} is a link; nothing more restored")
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
    print("[mysterion] restore finished; your provider settings and sign-in were left as they were")
    return 0


if __name__ == "__main__":
    sys.exit(main())
