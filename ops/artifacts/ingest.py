#!/usr/bin/env python3
"""Federation release ingestion: verified build -> quarantine -> storage -> receipt.

GitHub remains source and provenance; this module moves only independently
verified artifacts into Federation storage. It never executes archived content.

Modes:
  --source-dir DIR   pre-fetched, operator-verified release directory containing
                     manifest.json and artifacts (offline/deterministic testing)
  --github REPO TAG  fetch assets from a GitHub release with the authenticated
                     gh CLI, then verify them the same way

The manifest maps artifact names to exact SHA-256 and size. All artifacts are
verified before any object is stored; a single mismatch aborts the ingest and
writes no receipt. Stored objects are addressed by SHA-256 and returned with a
storage object id in the receipt. Private source archives are never placed in
public storage: the caller must supply a storage token scoped to the class.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MANIFEST_SCHEMA = "aift.release-manifest.v1"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fail(message: str) -> "None":
    sys.stderr.write(json.dumps({"event": "ingest_rejected", "error": message}) + "\n")
    raise SystemExit(4)


def load_manifest(path: Path, trusted_sha256: str | None) -> dict:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if trusted_sha256 and digest != trusted_sha256:
        fail(f"manifest digest {digest} != trusted {trusted_sha256}")
    try:
        manifest = json.loads(raw)
    except ValueError:
        fail("manifest is not valid JSON")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        fail("unexpected manifest schema")
    if not isinstance(manifest.get("artifacts"), list) or not manifest["artifacts"]:
        fail("manifest has no artifacts")
    for item in manifest["artifacts"]:
        if set(item) != {"name", "sha256", "size"}:
            fail(f"invalid artifact entry: {item.get('name')}")
        if len(item["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in item["sha256"]):
            fail(f"bad sha256 for {item['name']}")
        if not isinstance(item["size"], int) or item["size"] < 0:
            fail(f"bad size for {item['name']}")
    return manifest


def fetch_source(source_dir: Path, manifest: dict) -> dict[str, Path]:
    root = source_dir
    found: dict[str, Path] = {}
    for item in manifest["artifacts"]:
        path = root / item["name"]
        if not path.is_file() or path.is_symlink():
            fail(f"missing or unsafe artifact: {item['name']}")
        found[item["name"]] = path
    return found


def fetch_github(repo: str, tag: str, manifest: dict, directory: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for item in manifest["artifacts"]:
        target = directory / item["name"]
        if target.exists():
            found[item["name"]] = target
            continue
        subprocess.run(["gh", "release", "download", tag, "--repo", repo,
                        "--pattern", item["name"], "--dir", str(directory)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not target.is_file():
            fail(f"asset not found in release: {item['name']}")
        found[item["name"]] = target
    return found


def verify(files: dict[str, Path], manifest: dict) -> None:
    for item in manifest["artifacts"]:
        path = files[item["name"]]
        if path.is_symlink() or not path.is_file():
            fail(f"unsafe artifact: {item['name']}")
        size = path.stat().st_size
        if size != item["size"]:
            fail(f"size mismatch for {item['name']}: {size} != {item['size']}")
        digest = sha256_file(path)
        if digest != item["sha256"]:
            fail(f"sha256 mismatch for {item['name']}: {digest} != {item['sha256']}")


def upload(storage_base: str, token: str, name: str, path: Path, tenant: str) -> dict:
    req = urllib.request.Request(
        f"{storage_base.rstrip('/')}/v1/objects",
        data=path.read_bytes(), method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/octet-stream",
                 "X-Tenant": tenant},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        fail(f"storage upload failed for {name}: {exc.code} {exc.read()[:200]!r}")
    except urllib.error.URLError as exc:
        fail(f"storage unreachable: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest a verified release into Federation storage")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--github", nargs=2, metavar=("REPO", "TAG"))
    parser.add_argument("--trusted-manifest-sha256")
    parser.add_argument("--storage", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--tenant", default="default")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    manifest = load_manifest(args.manifest, args.trusted_manifest_sha256)
    with tempfile.TemporaryDirectory(prefix="aift-ingest-") as tmp:
        if args.source_dir:
            files = fetch_source(args.source_dir, manifest)
        elif args.github:
            files = fetch_github(args.github[0], args.github[1], manifest, Path(tmp))
        else:
            fail("one of --source-dir or --github is required")
        verify(files, manifest)

        stored = []
        for item in manifest["artifacts"]:
            result = upload(args.storage, args.token, item["name"], files[item["name"]], args.tenant)
            stored.append({"name": item["name"], "sha256": item["sha256"],
                           "size": item["size"], "object_id": result.get("object_id"),
                           "storage_sha256": result.get("sha256")})
            if result.get("object_id") != item["sha256"]:
                fail(f"storage returned a different object id for {item['name']}")

    receipt = {
        "schema": "aift.release-ingest-receipt.v1",
        "repository": manifest.get("repository"),
        "commit": manifest.get("commit"),
        "tag": manifest.get("tag"),
        "class": manifest.get("class", "public"),
        "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "storage": args.storage.rstrip("/"),
        "tenant": args.tenant,
        "artifacts": stored,
        "note": "Verified before storage; this receipt is not a signature or production acceptance.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"event": "INGEST_OK", "objects": len(stored),
                     "receipt": str(args.out)}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())