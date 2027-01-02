#!/usr/bin/env python3

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from pathlib import Path
from datetime import datetime, timezone

os.umask(0o077)

HOME = Path.home()
ROOT = HOME / ".local/share/aift-server"
WORKER = HOME / ".local/state/aift-server-worker"
REPO = HOME / "AIFT-Federation/repos/AIFT-OS"

SHA = "9404b94421bed0de080f5cb800fd4fe05e86124d"

STAMP = datetime.now(timezone.utc).strftime(
    "%Y%m%dT%H%M%SZ"
)

OUT = ROOT / "backups" / STAMP

NATIVE = ROOT / "build-home/.aift"

print("========== BACKUP PREFLIGHT ==========")

assert subprocess.check_output(
    ["git", "-C", str(REPO), "rev-parse", "HEAD"],
    text=True
).strip() == SHA

assert not subprocess.check_output(
    ["git", "-C", str(REPO), "status", "--porcelain"],
    text=True
).strip()

assert shutil.disk_usage(ROOT).free > 512 * 1024**2

OUT.mkdir(parents=True, mode=0o700, exist_ok=False)

groups = {
    "registry": ROOT / "registry",
    "native-registry": NATIVE / "registry",
    "native-sites": NATIVE / "sites",
    "evidence": ROOT / "evidence"
}

def digest(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)

    return h.hexdigest()

def inventory():

    files = {}

    for name, source in groups.items():

        assert source.is_dir()
        assert not source.is_symlink()

        for p in source.rglob("*"):

            if p.is_symlink():
                raise RuntimeError(
                    "Unexpected symbolic link: " + str(p)
                )

            if p.is_file():
                relative = Path(name) / p.relative_to(source)
                files[relative] = p

    return files

files = inventory()

total = sum(p.stat().st_size for p in files.values())

assert total < 128 * 1024**2, "Unexpected backup size"

before = {
    str(relative): digest(path)
    for relative, path in files.items()
}

print("========== PRESERVE SERVER DATA ==========")

for relative, source in files.items():

    target = OUT / relative

    target.parent.mkdir(
        parents=True, exist_ok=True
    )

    shutil.copy2(source, target)

    assert digest(target) == before[str(relative)]

after = {
    str(relative): digest(path)
    for relative, path in inventory().items()
}

assert before == after, \
    "Source files changed during backup"

print("Registries and native artifacts: PASS")

print("========== SQLITE ONLINE BACKUP ==========")

db = WORKER / "jobs.sqlite3"

assert db.is_file()
assert not db.is_symlink()

destination = OUT / "jobs.sqlite3"

source = sqlite3.connect(
    db.as_uri() + "?mode=ro",
    uri=True,
    timeout=30
)

target = sqlite3.connect(destination)

try:
    source.backup(target)

    assert target.execute(
        "PRAGMA integrity_check"
    ).fetchone()[0] == "ok"

    jobs = target.execute(
        "SELECT COUNT(*) FROM jobs"
    ).fetchone()[0]

    receipts = target.execute(
        "SELECT COUNT(*) FROM receipts"
    ).fetchone()[0]

finally:
    target.close()
    source.close()

print("Worker database backup: PASS")
print("Jobs:", jobs)
print("Receipts:", receipts)

print("========== CREATE INTEGRITY MANIFEST ==========")

manifest = {}

for p in OUT.rglob("*"):
    if p.is_file():
        manifest[str(p.relative_to(OUT))] = digest(p)

(OUT / "SHA256.json").write_text(
    json.dumps(manifest, indent=2, sort_keys=True)
)

print("========== ISOLATED RESTORE TEST ==========")

with tempfile.TemporaryDirectory(
    prefix="restore-test-",
    dir=ROOT / "backups"
) as tmp:

    restored = Path(tmp) / "restored"

    shutil.copytree(OUT, restored)

    for name, expected in manifest.items():

        assert digest(restored / name) == expected

    print("Restored file integrity: PASS")

    registry = json.loads(
        (restored / "native-registry/sites.json").read_text()
    )

    site = next(
        s for s in registry["sites"]
        if s["slug"] == "aift-sovereign-cloud"
    )

    deployment = next(
        d for d in registry["deployments"]
        if d["id"] == site["activeDeploymentId"]
    )

    assert site["status"] == "active"
    assert deployment["healthStatus"] == "healthy"

    relative = Path(
        deployment["artifactPath"]
    ).relative_to(NATIVE / "sites")

    artifact = restored / "native-sites" / relative

    assert site["title"].encode() in artifact.read_bytes()

    print("Restored website artifact: PASS")

    sys.path.insert(0, str(REPO))

    from federation_automation.receipts import Ledger

    ledger = Ledger(str(restored / "jobs.sqlite3"))

    try:

        assert ledger.verify_chain()

        assert ledger.db.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"

    finally:
        ledger.db.close()

    print("Restored receipt chain: PASS")
    print("Restored SQLite integrity: PASS")

summary = {
    "status": "PASS",
    "node": "sacramento-node-001",
    "backup": str(OUT),
    "files_verified": len(manifest),
    "jobs_preserved": jobs,
    "receipts_preserved": receipts,
    "restore_integrity": True,
    "credentials_included": False,
    "production_services_modified": False,
    "backup_location": "local-device"
}

(OUT / "acceptance.json").write_text(
    json.dumps(summary, indent=2)
)

print(json.dumps(summary, indent=2))

print("========== BACKUP VERIFIED ==========")

