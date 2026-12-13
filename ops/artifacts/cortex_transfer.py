#!/usr/bin/env python3
"""Private Cortex artifact transport over the existing Sovereign Cloud object API.

Operator-side only. Input must be a frozen, privately managed bundle, not a
live build directory. Transport integrity is not independent build provenance.
No runner token, publication, signing, archive extraction or route changes.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import secrets
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

REPO = "AIFreedomTrustFederation/c-848263"
SCHEMA = "aift.cortex.bundle-transport.v1"
FIELDS = {"repository", "ref", "sha", "bundle_id", "bundle_sha256"}
HEX = re.compile(r"[0-9a-f]{64}\Z")
MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_FILES = 10000
MAX_MANIFEST = 8 * 1024 * 1024
DIGEST = Path(__file__).resolve().parent.parent / "sovereign-runner/cortex-bundle-digest.sh"


class Rejected(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Rejected(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def decode(data):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            require(key not in value, "duplicate JSON field")
            value[key] = item
        return value
    return json.loads(data, object_pairs_hook=unique)


def read_regular(path, limit, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit,
                "unsafe or oversized input file")
        if private:
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                    "credential must be owner-private")
        data = stream.read(limit + 1)
        require(len(data) == info.st_size and len(data) <= limit, "input size changed")
    return data


def subject_ok(subject):
    require(isinstance(subject, dict) and set(subject) == FIELDS, "invalid subject fields")
    require(subject["repository"] == REPO and subject["ref"] == "refs/heads/main",
            "wrong repository or ref")
    commit = subject["sha"]
    require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit),
            "invalid source commit")
    bid, digest = subject["bundle_id"], subject["bundle_sha256"]
    require(isinstance(bid, str) and len(bid) <= 100 and
            re.fullmatch(commit + r"-[0-9]+-[0-9]+", bid), "invalid bundle identity")
    require(isinstance(digest, str) and HEX.fullmatch(digest), "invalid bundle digest")
    return subject


def safe_name(name):
    require(isinstance(name, str) and 0 < len(name.encode()) <= 400,
            "invalid inventory name")
    require(not any(ord(c) < 32 or ord(c) == 127 for c in name)
            and "\\" not in name and ":" not in name
            and all(p not in ("", ".", "..") for p in name.split("/")),
            "unsafe inventory path")
    require(name in {"commit.txt", "preflight.json"} or name.startswith("dist/"),
            "unexpected bundle entry")
    return name


def private_root(root):
    require(root.is_absolute() and root.is_dir() and not root.is_symlink(),
            "private absolute directory required")
    info = root.stat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "directory must be owner-private")
    return root


@contextmanager
def pinned_private_root(root):
    """Linux descriptor-relative traversal, rejecting symlinks at every level."""
    require(root.is_absolute() and ".." not in root.parts, "absolute safe directory required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in root.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "directory must be owner-private")
        yield fd
    finally:
        os.close(fd)


def require_same_root(root, fd):
    with pinned_private_root(root) as current:
        original, observed = os.fstat(fd), os.fstat(current)
        require((original.st_dev, original.st_ino) == (observed.st_dev, observed.st_ino),
                "quarantine root changed during restore")


def exists_at(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def write_at(root_fd, name, data):
    """Create only regular, exclusive outputs relative to the private stage."""
    parts = safe_name(name).split("/")
    fd = os.dup(root_fd)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, flags, dir_fd=fd)
            os.fsync(fd)
            os.close(fd)
            fd = next_fd
        out = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                      0o600, dir_fd=fd)
        with os.fdopen(out, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_no_replace(fd, source, target):
    """Linux renameat2: atomic no-replace, even if a noncooperating writer races."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise Rejected("atomic no-replace rename unavailable") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(fd, os.fsencode(source), fd, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise Rejected("bundle already quarantined")
        raise OSError(error, os.strerror(error))


def inventory_ok(items):
    require(isinstance(items, list) and 0 < len(items) <= MAX_FILES, "invalid inventory count")
    paths = {}
    total = 0
    for item in items:
        require(isinstance(item, dict) and set(item) == {"name", "size", "sha256"},
                "invalid inventory entry")
        name = safe_name(item["name"])
        size, digest = item["size"], item["sha256"]
        require(type(size) is int and 0 <= size <= MAX_FILE and
                isinstance(digest, str) and HEX.fullmatch(digest), "invalid object size or hash")
        if size == 0:
            require(digest == sha(b""), "wrong empty-object digest")
        require(name.casefold() not in paths, "duplicate inventory path")
        paths[name.casefold()] = name
        total += size
    require(total <= MAX_TOTAL, "bundle quota exceeded")
    require({"commit.txt", "preflight.json", "dist/index.html",
             "dist/release-marker.json"} <= set(paths.values()), "incomplete bundle")
    dirs = {}
    for name in paths.values():
        parts = name.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            folded = parent.casefold()
            require(folded not in paths, "file/directory collision")
            require(dirs.setdefault(folded, parent) == parent, "case-colliding directory")
    return items


def bundle_digest(root, pinned_fd=None):
    # The child inherits the directory descriptor. '/.' makes the procfs
    # descriptor path a directory rather than a symlink for the digest script.
    path = str(root) if pinned_fd is None else f"/proc/self/fd/{pinned_fd}/."
    result = subprocess.run(["/bin/bash", str(DIGEST), path],
                            env={"PATH": "/usr/bin:/bin", "LANG": "C",
                                 "CORTEX_BUNDLE_MAX_BYTES": str(MAX_TOTAL)},
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            pass_fds=() if pinned_fd is None else (pinned_fd,),
                            timeout=120, check=False)
    require(result.returncode == 0, "bundle digest verification failed")
    digest = result.stdout.decode().strip()
    require(HEX.fullmatch(digest), "invalid computed bundle digest")
    return digest


def verify_bundle(root, subject, pinned_fd=None):
    require(read_regular(root / "commit.txt", 128) == (subject["sha"] + "\n").encode(),
            "commit marker mismatch")
    require(decode(read_regular(root / "dist/release-marker.json", 4096)) ==
            {"commit": subject["sha"], "repository": REPO}, "release marker mismatch")
    require(bundle_digest(root, pinned_fd) == subject["bundle_sha256"], "bundle digest mismatch")


def snapshot(source, target, subject):
    private_root(source)
    require(not target.resolve().is_relative_to(source.resolve()), "overlapping snapshot roots")
    items = []
    total = 0
    for folder, dirs, names in os.walk(source, followlinks=False):
        for name in dirs:
            entry = Path(folder) / name
            require(stat.S_ISDIR(entry.lstat().st_mode), "unsafe directory in input")
            relative = entry.relative_to(source).as_posix()
            require(relative == "dist" or relative.startswith("dist/"), "unexpected directory")
        for name in names:
            src = Path(folder) / name
            relative = safe_name(src.relative_to(source).as_posix())
            data = read_regular(src, min(MAX_FILE, MAX_TOTAL - total))
            total += len(data)
            items.append({"name": relative, "size": len(data), "sha256": sha(data)})
            require(len(items) <= MAX_FILES, "too many files")
            dst = target / relative
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with dst.open("xb") as stream:
                stream.write(data)
    items.sort(key=lambda item: item["name"])
    inventory_ok(items)
    verify_bundle(target, subject)
    return items


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Rejected("storage redirect rejected")


class Objects:
    """Existing private object service; no network access from build workloads."""
    def __init__(self, base, token_file):
        parsed = urlsplit(base)
        require(parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1")
                and parsed.port and not parsed.username and not parsed.password
                and parsed.path in ("", "/") and not parsed.query and not parsed.fragment,
                "storage must be a loopback HTTP origin (use approved local transport)")
        self.base = base.rstrip("/")
        token = read_regular(token_file, 4096, private=True).decode().strip()
        require(bool(token) and not any(c.isspace() or ord(c) < 32 for c in token),
                "invalid storage credential")
        self.headers = {"Authorization": "Bearer " + token}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, digest, limit):
        require(isinstance(digest, str) and HEX.fullmatch(digest), "invalid object ID")
        req = urllib.request.Request(self.base + "/v1/tenant-objects/" + digest, headers=self.headers)
        with self.opener.open(req, timeout=120) as response:
            require(response.status == 200 and response.headers.get("X-Object-Identity") == "tenant-v1",
                    "tenant-scoped storage read rejected")
            data = response.read(limit + 1)
        require(len(data) <= limit and sha(data) == digest, "storage object digest/size mismatch")
        return data

    def put(self, data):
        digest = sha(data)
        if not data:
            return digest  # Empty files are represented by their exact empty digest.
        req = urllib.request.Request(self.base + "/v1/tenant-objects", data=data, method="POST",
                  headers={**self.headers, "Content-Type": "application/octet-stream"})
        with self.opener.open(req, timeout=120) as response:
            require(response.status == 201, "storage write rejected")
            result = decode(response.read(65537))
        require(isinstance(result, dict) and result.get("identity") == "tenant-v1"
                and isinstance(result.get("object_id"), str) and HEX.fullmatch(result["object_id"])
                and result["object_id"] != digest and result.get("sha256") == digest
                and result.get("size") == len(data), "storage returned wrong tenant object identity")
        require(self.get(digest, len(data)) == data, "storage readback mismatch")
        return digest


def export_bundle(source, subject, objects):
    subject_ok(subject)
    with tempfile.TemporaryDirectory(prefix="cortex-transfer-") as temp:
        target = Path(temp)
        items = snapshot(source, target, subject)
        for item in items:
            data = read_regular(target / item["name"], MAX_FILE)
            require(len(data) == item["size"] and sha(data) == item["sha256"],
                    "snapshot changed")
            require(objects.put(data) == item["sha256"], "object identity mismatch")
        manifest = canonical({"schema": SCHEMA, "subject": subject, "files": items})
        require(len(manifest) <= MAX_MANIFEST, "manifest too large")
        manifest_id = objects.put(manifest)
    return {"schema": "aift.cortex.transport-receipt.v1", "subject": subject,
            "manifest_sha256": manifest_id, "files": len(items),
            "outcome": "STORED_AND_READ_BACK", "release_authorized": False}


def restore_bundle(root, subject, manifest_id, objects):
    subject_ok(subject)
    with pinned_private_root(root) as root_fd:
        raw = objects.get(manifest_id, MAX_MANIFEST)
        manifest = decode(raw)
        require(isinstance(manifest, dict) and set(manifest) == {"schema", "subject", "files"}
                and manifest["schema"] == SCHEMA and manifest["subject"] == subject,
                "manifest subject mismatch")
        items = inventory_ok(manifest["files"])
        target = subject["bundle_id"]
        fd = os.open(".transfer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=root_fd)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and not info.st_mode & 0o077, "unsafe quarantine lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require_same_root(root, root_fd)
            require(not exists_at(root_fd, target), "bundle already quarantined")
            staging = ".incoming-" + secrets.token_hex(16)
            os.mkdir(staging, 0o700, dir_fd=root_fd)
            try:
                stage_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                   dir_fd=root_fd)
                try:
                    for item in items:
                        data = objects.get(item["sha256"], item["size"]) if item["size"] else b""
                        require(len(data) == item["size"] and sha(data) == item["sha256"],
                                "restored object identity mismatch")
                        write_at(stage_fd, item["name"], data)
                    verify_bundle(Path(f"/proc/self/fd/{stage_fd}"), subject, stage_fd)
                    require_same_root(root, root_fd)
                    # Check the stage directory's name still identifies the
                    # pinned inode. The root must be inaccessible to workers.
                    named = os.stat(staging, dir_fd=root_fd, follow_symlinks=False)
                    pinned = os.fstat(stage_fd)
                    require((named.st_dev, named.st_ino) == (pinned.st_dev, pinned.st_ino),
                            "staging directory changed")
                    os.fsync(stage_fd)
                    rename_no_replace(root_fd, staging, target)
                    os.fsync(root_fd)
                finally:
                    os.close(stage_fd)
            finally:
                if exists_at(root_fd, staging):
                    shutil.rmtree(staging, dir_fd=root_fd)
        finally:
            os.close(fd)
    return {"schema": "aift.cortex.transport-receipt.v1", "subject": subject,
            "manifest_sha256": manifest_id, "files": len(items),
            "outcome": "QUARANTINED_NOT_ACCEPTED", "release_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("export", "restore"))
    parser.add_argument("--subject", type=Path, required=True)
    parser.add_argument("--storage", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--trusted-manifest-sha256")
    args = parser.parse_args()
    try:
        subject = subject_ok(decode(read_regular(args.subject, 65536)))
        objects = Objects(args.storage, args.token_file)
        if args.operation == "export":
            require(args.trusted_manifest_sha256 is None, "unexpected manifest argument")
            receipt = export_bundle(args.directory, subject, objects)
        else:
            require(args.trusted_manifest_sha256 is not None,
                    "independently supplied manifest SHA-256 required")
            receipt = restore_bundle(args.directory, subject, args.trusted_manifest_sha256, objects)
        print(json.dumps(receipt, sort_keys=True))
        return 0
    except Rejected as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": str(exc), "release_authorized": False}))
        return 4
    except Exception as exc:
        print(json.dumps({"outcome": "REJECTED", "reason": type(exc).__name__,
                          "release_authorized": False}))
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
