#!/usr/bin/env python3
"""Federation static application origin.

Serves one immutable, verified release bundle. Every file is read exactly once,
without following symlinks at any level, and the digest is computed over those
same bytes before the socket binds; a mismatch exits non-zero and never serves.
Requests are answered only from that verified in-memory snapshot, so bytes
written to the root after startup are never served, and the digest and ETags in
responses describe exactly what is sent.

A monitor re-scans the on-disk root on an interval. Any divergence latches the
origin into an integrity failure: /healthz answers 503 with ready=false until an
operator restarts it against a re-verified release. /healthz also reports
whether this process could modify its own release tree (the write boundary), so
promotion can refuse an origin that is able to rewrite what it was accepted for.
The process does not execute bundle contents or list directories.

Native-process implementation: no Docker required (see docs/federation-cloud.md).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import ssl
import stat
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_DEFAULT = "AIFreedomTrustFederation/c-848263"
# A content-hash token: 8+ URL-safe characters with at least one digit or capital,
# so ordinary words ("-worker", "-config", "-header") are never marked immutable.
HASHED_ASSET = re.compile(
    r"[-.](?=[0-9a-zA-Z_-]*[0-9A-Z])[0-9a-zA-Z_-]{8,}"
    r"\.(?:js|mjs|css|woff2?|ttf|otf|png|jpe?g|gif|webp|svg|ico|wasm)$"
)
NO_CACHE_NAMES = {"index.html", "release-marker.json", "service-worker.js", "sw.js"}
# Same default bound as ops/sovereign-runner/cortex-bundle-digest.sh.
MAX_BUNDLE_BYTES_DEFAULT = 268435456
MAX_TREE_ENTRIES = 20000
MAX_FILES = 10000
MAX_FILE_BYTES = 64 * 1024 * 1024
INTEGRITY_INTERVAL_DEFAULT = 30.0
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
TEXT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".wasm": "application/wasm",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".map": "application/json; charset=utf-8",
}
# Administrative, quarantine and storage surfaces are never public origins.
BLOCKED_PREFIXES = ("/admin", "/storage", "/quarantine", "/_aift", "/.git", "/.ssh")
BLOCKED_SEGMENTS = {"admin", "storage", "quarantine", "_aift", ".git", ".ssh"}
CSP_TEMPLATE = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
    "script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "font-src 'self' data:; connect-src 'self' {connect}; manifest-src 'self'; form-action 'self'"
)
CONNECT_DEFAULT = (
    "https://mysterion.aifreedomtrust.com https://*.aifreedomtrust.com "
    "wss://*.aifreedomtrust.com"
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


@dataclass(frozen=True)
class Entry:
    """One verified file. ``data`` is None when the scan did not retain bytes."""

    data: bytes | None
    size: int
    sha256: str
    mtime: float

    @property
    def etag(self) -> str:
        return '"' + self.sha256[:32] + '"'


@dataclass(frozen=True)
class Scan:
    digest: str
    entries: dict[str, Entry]
    dirs: frozenset[str]
    origin_can_modify: bool
    read_only_filesystem: bool
    modifiable_paths: tuple[str, ...]


def _modifiable(info: os.stat_result, name: str, dir_fd: int | None, read_only: bool) -> bool:
    """Could this process change the entry (rewrite, re-permission, add or unlink)?"""
    if read_only:
        return False
    euid = os.geteuid()
    if euid == 0 or info.st_uid == euid:
        return True  # root bypasses modes; an owner can always chmod.
    try:
        return os.access(name, os.W_OK, dir_fd=dir_fd)
    except (NotImplementedError, OSError):
        return True  # cannot prove the boundary: report it as open


def _ancestor_boundary(root: Path) -> list[str]:
    """Check every parent, including the ability to rename its child entry.

    A sticky directory such as /tmp does not let an unrelated user rename a
    foreign-owned child. Root or the directory/child owner remains capable.
    Symlink ancestors are never accepted as release identity.
    """
    if ".." in root.parts:
        raise ValueError("unsafe release root ancestry")
    root = root.absolute()
    modified = []
    for child in (root, *root.parents):
        info = child.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("release ancestry must contain real directories")
        if child == child.parent:
            break
        parent = child.parent
        parent_info = parent.lstat()
        if not stat.S_ISDIR(parent_info.st_mode):
            raise ValueError("release ancestry must contain real directories")
        readonly = bool(os.statvfs(parent).f_flag & os.ST_RDONLY)
        if _modifiable(parent_info, str(parent), None, readonly):
            if (parent_info.st_mode & stat.S_ISVTX and
                    os.geteuid() not in (0, parent_info.st_uid, info.st_uid)):
                continue
            modified.append(str(parent))
    return modified


def _scan(root: Path, max_bytes: int | None, retain: bool, retain_metadata: bool = False) -> Scan:
    """Read every regular file once without following symlinks at any level.

    Directories are opened relative to their parent descriptor with O_NOFOLLOW
    (os.fwalk), and files with O_NOFOLLOW|O_NONBLOCK, so a symlink, FIFO or
    device swapped in during the scan is rejected instead of followed or
    blocked on. The digest construction is unchanged: sorted
    "relpath\\nsize\\nsha256" lines, joined by newlines, then SHA-256.
    """
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("release root must be a real directory")
    entries: dict[str, Entry] = {}
    dirs: set[str] = set()
    modifiable = _ancestor_boundary(root)
    total = 0
    tree_entries = 0
    seen = set()
    read_only = bool(os.statvfs(root).f_flag & os.ST_RDONLY)

    def _fail(exc: OSError) -> None:
        raise ValueError(f"unreadable directory in release: {exc.filename}: {exc.strerror}")

    for dirpath, dirnames, filenames, dir_fd in os.fwalk(root, follow_symlinks=False, onerror=_fail):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        tree_entries += len(dirnames) + len(filenames)
        if tree_entries > MAX_TREE_ENTRIES or len(entries) + len(filenames) > MAX_FILES:
            raise ValueError("release inventory exceeds entry limit")
        for name in (*dirnames, *filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if (any(ord(c) < 32 or ord(c) == 127 for c in name)
                    or chr(92) in name or ":" in name or rel.casefold() in seen):
                raise ValueError("unsafe or duplicate release entry")
            seen.add(rel.casefold())
        dirs.add(rel_dir)
        dir_info = os.fstat(dir_fd)
        dir_read_only = bool(os.fstatvfs(dir_fd).f_flag & os.ST_RDONLY)
        if _modifiable(dir_info, ".", dir_fd, dir_read_only):
            modifiable.append(rel_dir or ".")
        dirnames.sort()
        for name in dirnames:
            child = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISDIR(child.st_mode):
                raise ValueError(f"symlink or special entry in release: {rel_dir}/{name}")
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            try:
                fd = os.open(name, _OPEN_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise ValueError(f"symlink or unreadable entry in release: {rel}: {exc.strerror}") from None
            with os.fdopen(fd, "rb", buffering=0) as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"non-regular file in release: {rel}")
                if st.st_size > MAX_FILE_BYTES:
                    raise ValueError("release file exceeds size limit")
                total += st.st_size
                if max_bytes is not None and total > max_bytes:
                    raise ValueError(f"release exceeds {max_bytes} bytes")
                h = hashlib.sha256()
                retain_entry = retain or (retain_metadata and rel == "release-marker.json")
                chunks: list[bytes] = []
                read = 0
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    read += len(chunk)
                    if read > st.st_size:
                        raise ValueError(f"file grew during verification: {rel}")
                    h.update(chunk)
                    if retain_entry:
                        chunks.append(chunk)
                if read != st.st_size:
                    raise ValueError(f"file changed during verification: {rel}")
                file_read_only = bool(os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY)
                if _modifiable(st, name, dir_fd, file_read_only):
                    modifiable.append(rel)
                entries[rel] = Entry(b"".join(chunks) if retain_entry else None, st.st_size,
                                     h.hexdigest(), st.st_mtime)
    lines = sorted(f"{rel}\n{e.size}\n{e.sha256}" for rel, e in entries.items())
    return Scan(sha256_bytes("\n".join(lines).encode()), entries, frozenset(dirs),
                bool(modifiable), read_only, tuple(modifiable[:8]))


def root_digest(root: Path) -> str:
    """Deterministic digest over relative path + size + sha256, sorted."""
    return _scan(root, None, retain=False).digest


class Release:
    def __init__(self, root: Path, commit: str, repository: str, expected_digest: str | None,
                 *, max_bytes: int = MAX_BUNDLE_BYTES_DEFAULT, retain: bool = True):
        self.root = root
        self.commit = commit
        self.repository = repository
        self.max_bytes = max_bytes
        self.started = time.time()
        self._lock = threading.Lock()
        self._verify(expected_digest, retain)

    def _verify(self, expected_digest: str | None, retain: bool) -> None:
        if not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("release root must be a real directory")
        # Non-serving preflight retains only the marker bytes, not the bundle.
        scan = _scan(self.root, self.max_bytes, retain=retain, retain_metadata=True)
        marker_entry = scan.entries.get("release-marker.json")
        if marker_entry is None:
            raise ValueError("release-marker.json missing")
        marker = json.loads(marker_entry.data.decode("utf-8"))
        if not isinstance(marker, dict):
            raise ValueError("release-marker.json is not an object")
        if marker.get("commit") != self.commit:
            raise ValueError(f"marker commit {marker.get('commit')} != {self.commit}")
        if marker.get("repository") != self.repository:
            raise ValueError("marker repository mismatch")
        index = scan.entries.get("index.html")
        if index is None or index.size == 0:
            raise ValueError("index.html missing or empty")
        if expected_digest and scan.digest != expected_digest:
            raise ValueError(f"release digest {scan.digest} != expected {expected_digest}")
        if not retain:
            scan = Scan(scan.digest, {k: Entry(None, e.size, e.sha256, e.mtime)
                                      for k, e in scan.entries.items()},
                        scan.dirs, scan.origin_can_modify, scan.read_only_filesystem,
                        scan.modifiable_paths)
        self.digest = scan.digest
        self.entries = scan.entries
        self.dirs = scan.dirs
        self.file_count = len(scan.entries)
        self._integrity = {
            "state": "verified",
            "served_from": "verified-memory-snapshot" if retain else "not-serving",
            "checked_at": _utc(self.started),
            "checks": 1,
            "disk_digest": scan.digest,
            "error": None,
        }
        self._boundary = self._boundary_from(scan)
        self._initially_protected = not scan.origin_can_modify

    @staticmethod
    def _boundary_from(scan: Scan) -> dict:
        return {
            "origin_uid": os.geteuid(),
            "read_only_filesystem": scan.read_only_filesystem,
            "origin_can_modify": scan.origin_can_modify,
            "modifiable_paths": list(scan.modifiable_paths),
        }

    def check_disk(self) -> dict:
        """Re-scan the on-disk root. Divergence latches; recovery needs a restart."""
        try:
            scan = _scan(self.root, self.max_bytes, retain=False)
            disk, error = scan.digest, None
            boundary = self._boundary_from(scan)
        except (OSError, ValueError) as exc:
            disk, error, boundary = None, str(exc), None
        with self._lock:
            self._integrity["checks"] += 1
            self._integrity["checked_at"] = _utc()
            if boundary is not None:
                self._boundary = boundary
            boundary_lost = self._initially_protected and boundary is not None and boundary["origin_can_modify"]
            if boundary_lost:
                error = "origin write boundary degraded"
            if self._integrity["state"] == "verified" and (disk != self.digest or boundary_lost):
                self._integrity.update({"state": "tampered", "disk_digest": disk,
                                        "error": error or "on-disk release diverged from served digest",
                                        "detected_at": _utc()})
                sys.stderr.write(json.dumps({"level": "error", "event": "integrity_failure",
                                             "served_digest": self.digest, "disk_digest": disk,
                                             "error": self._integrity["error"]}) + "\n")
                sys.stderr.flush()
            elif self._integrity["state"] == "verified":
                self._integrity["disk_digest"] = disk
            return dict(self._integrity)

    def integrity(self) -> dict:
        with self._lock:
            return dict(self._integrity)

    def boundary(self) -> dict:
        with self._lock:
            return dict(self._boundary)

    def monitor(self, interval: float, stopping: threading.Event) -> threading.Thread:
        def loop() -> None:
            while not stopping.wait(interval):
                self.check_disk()

        thread = threading.Thread(target=loop, name="integrity-monitor", daemon=True)
        thread.start()
        return thread

    @staticmethod
    def cache_control(name: str) -> str:
        if name in NO_CACHE_NAMES:
            return "no-cache"
        if HASHED_ASSET.search(name):
            return "public, max-age=31536000, immutable"
        return "public, max-age=3600"


class UnsafePath(Exception):
    """The request path must not be served or SPA-fallback."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aift-origin"
    sys_version = ""
    release: Release
    app = "aift-app"
    allow_spa = True
    assume_tls = False
    extra_headers: dict[str, str] = {}

    def log_message(self, *args) -> None:  # noqa: A003 - base API
        return

    def _log(self, status: int, size: int, started: float) -> None:
        record = {
            "ts": _utc(),
            "level": "info" if status < 400 else "warn",
            "method": self.command,
            "path": self.path,
            "status": status,
            "bytes": size,
            "ms": round((time.time() - started) * 1000, 2),
            "client": self.client_address[0] if self.client_address else "",
        }
        sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
        sys.stderr.flush()

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            CSP_TEMPLATE.format(connect=CONNECT_DEFAULT),
        )
        if self.assume_tls:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _common_headers(self, length: int, ctype: str | None, cache: str | None) -> None:
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self._security_headers()
        if cache:
            self.send_header("Cache-Control", cache)
        for key, value in self.extra_headers.items():
            self.send_header(key, value)

    def _send_error_json(self, status: int, message: str, started: float) -> None:
        body = json.dumps({"error": message, "status": status}).encode()
        self.send_response(status)
        self._common_headers(len(body), "application/json; charset=utf-8", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._log(status, len(body) if self.command != "HEAD" else 0, started)

    def _resolve(self, path: str) -> str | None:
        """Map a URL path to a verified snapshot entry (relative path).

        Returns None only when the path is simply absent from the release.
        Raises UnsafePath for traversal, blocked administrative segments,
        directories without an index, and control characters, so the SPA
        fallback can never mask an attack as index.html. The disk is never
        consulted: anything added to the root after startup does not exist here.
        """
        raw = unquote(path, errors="strict")
        if "\x00" in raw or "\\" in raw:
            raise UnsafePath()
        if raw != "/" and raw.startswith("//"):
            raise UnsafePath()
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise UnsafePath()
        if any(p.casefold() in BLOCKED_SEGMENTS for p in parts[:1]):
            raise UnsafePath()
        rel = "/".join(parts)
        if rel in self.release.entries:
            return rel
        if rel in self.release.dirs:
            index = f"{rel}/index.html" if rel else "index.html"
            if index in self.release.entries:
                return index
            raise UnsafePath()
        return None

    def _serve_entry(self, rel: str, started: float, head_only: bool) -> None:
        entry = self.release.entries[rel]
        data = entry.data or b""
        size = entry.size
        name = rel.rsplit("/", 1)[-1]
        ctype = TEXT_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
        cache = self.release.cache_control(name)
        etag = entry.etag
        last_modified = self.date_time_string(entry.mtime)
        if_none_match = self.headers.get("If-None-Match")
        if if_none_match and etag in if_none_match:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", "0")
            self._security_headers()
            self.end_headers()
            self._log(304, 0, started)
            return
        rng = self.headers.get("Range")
        status = 200
        start, end = 0, size - 1
        if rng:
            status, start, end = self._parse_range(rng, size)
            if status == 416:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self._security_headers()
                self.end_headers()
                self._log(416, 0, started)
                return
        if_range = self.headers.get("If-Range")
        if if_range and if_range != etag and if_range != last_modified:
            status, start, end = 200, 0, size - 1
        length = max(0, end - start + 1)
        self.send_response(status)
        self._common_headers(length, ctype, cache if status == 200 else "private, max-age=0, must-revalidate")
        self.send_header("ETag", etag)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", last_modified)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            self._log(status, 0, started)
            return
        if length:
            self.wfile.write(memoryview(data)[start:end + 1])
        self._log(status, length, started)

    @staticmethod
    def _parse_range(value: str, size: int) -> tuple[int, int, int]:
        if not value.startswith("bytes="):
            return 200, 0, size - 1
        spec = value[6:].split(",")[0].strip()
        try:
            first, _, last = spec.partition("-")
            if first == "":
                suffix = int(last)
                if suffix <= 0:
                    return 416, 0, 0
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(first)
                end = int(last) if last else size - 1
        except ValueError:
            return 416, 0, 0
        if start > end or start >= size:
            return 416, 0, 0
        return 206, start, min(end, size - 1)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head_only=True)

    def _healthz(self, started: float, head_only: bool) -> None:
        integrity = self.release.integrity()
        ok = integrity["state"] == "verified"
        body = json.dumps({
            "status": "ok" if ok else "integrity_failure", "ready": ok, "app": self.app,
            "commit": self.release.commit, "digest": self.release.digest,
            "files": self.release.file_count, "uptime_s": round(time.time() - self.release.started, 3),
            "integrity": integrity, "write_boundary": self.release.boundary(),
        }, separators=(",", ":")).encode()
        status = 200 if ok else 503
        self.send_response(status)
        self._common_headers(len(body), "application/json; charset=utf-8", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        self._log(status, 0 if head_only else len(body), started)

    def _handle(self, head_only: bool) -> None:
        started = time.time()
        try:
            parts = urlsplit(self.path)
            path = unquote(parts.path, errors="strict")
        except (UnicodeDecodeError, ValueError):
            self._send_error_json(400, "bad request path", started)
            return
        if path.rstrip("/") == "/healthz":
            self._healthz(started, head_only)
            return
        try:
            rel = self._resolve(parts.path)
        except (UnsafePath, UnicodeDecodeError, ValueError):
            self._send_error_json(404, "not found", started)
            return
        if rel is not None:
            self._serve_entry(rel, started, head_only)
            return
        # SPA fallback only for document navigations without an asset extension.
        looks_like_asset = bool(re.search(r"\.[a-zA-Z0-9]{1,8}$", path))
        if self.allow_spa and not looks_like_asset and "text/html" in (
            self.headers.get("Accept") or "text/html"
        ):
            self._serve_entry("index.html", started, head_only)
            return
        self._send_error_json(404, "not found", started)

    def do_OPTIONS(self) -> None:  # noqa: N802
        started = time.time()
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range, If-None-Match, If-Range, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()
        self._log(204, 0, started)

    def do_POST(self) -> None:  # noqa: N802
        self._send_error_json(405, "method not allowed", time.time())


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Federation static application origin")
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--expected-commit", required=True)
    p.add_argument("--expected-digest", default="")
    p.add_argument("--repository", default=REPO_DEFAULT)
    p.add_argument("--app", default="mysterion-cortex")
    p.add_argument("--no-spa", action="store_true")
    p.add_argument("--tls-cert", type=Path)
    p.add_argument("--tls-key", type=Path)
    p.add_argument("--assume-tls", action="store_true")
    p.add_argument("--max-bundle-bytes", type=int, default=MAX_BUNDLE_BYTES_DEFAULT)
    p.add_argument("--integrity-interval", type=float, default=INTEGRITY_INTERVAL_DEFAULT,
                   help="seconds between on-disk re-verification scans (0.1-3600)")
    return p


def main() -> int:
    args = build_parser().parse_args()
    if (not re.fullmatch(r"[a-f0-9]{40}", args.expected_commit)
            or not re.fullmatch(r"[a-f0-9]{64}", args.expected_digest)
            or not 0.1 <= args.integrity_interval <= 3600
            or not 0 < args.max_bundle_bytes <= 512 * 1024 * 1024):
        sys.stderr.write(json.dumps({"level": "error", "event": "verify_failed",
                                     "error": "exact commit and digest, valid integrity interval and bundle bound required"}) + "\n")
        return 2
    try:
        release = Release(args.root, args.expected_commit, args.repository,
                          args.expected_digest or None, max_bytes=args.max_bundle_bytes)
    except (ValueError, OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        sys.stderr.write(json.dumps({"level": "error", "event": "verify_failed", "error": str(exc)}) + "\n")
        return 2
    Handler.release = release
    Handler.app = args.app
    Handler.allow_spa = not args.no_spa
    Handler.assume_tls = True if (args.tls_cert and args.tls_key) else args.assume_tls
    httpd = Server((args.bind, args.port), Handler)
    if args.tls_cert and args.tls_key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.tls_cert, args.tls_key)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    stopping = threading.Event()

    def _stop(*_args) -> None:
        stopping.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    release.monitor(args.integrity_interval, stopping)
    ready = {
        "event": "ready",
        "app": args.app,
        "commit": release.commit,
        "digest": release.digest,
        "files": release.file_count,
        "root": str(args.root),
        "bind": args.bind,
        "port": args.port,
        "tls": bool(args.tls_cert),
        "served_from": "verified-memory-snapshot",
        "integrity_interval_s": args.integrity_interval,
        "write_boundary": release.boundary(),
    }
    sys.stdout.write(json.dumps(ready, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
