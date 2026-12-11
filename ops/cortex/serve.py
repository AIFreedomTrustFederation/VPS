#!/usr/bin/env python3
"""Federation static application origin.

Serves one immutable, verified release bundle. The root is verified before the
socket binds; a mismatch exits non-zero and never serves. The process does not
execute bundle contents, follow symlinks out of the root, or list directories.

Native-process implementation: no Docker required (see docs/federation-cloud.md).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_DEFAULT = "AIFreedomTrustFederation/c-848263"
HASHED_ASSET = re.compile(r"[-.][0-9a-zA-Z0-9_-]{6,}\.(?:js|mjs|css|woff2?|ttf|otf|png|jpe?g|gif|webp|svg|ico|wasm)$")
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


def root_digest(root: Path) -> str:
    """Deterministic digest over relative path + size + sha256, sorted."""
    lines = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.is_symlink():
                raise ValueError(f"symlink in release: {full}")
            rel = full.relative_to(root).as_posix()
            lines.append(f"{rel}\n{full.stat().st_size}\n{sha256_file(full)}")
    lines.sort()
    return sha256_bytes("\n".join(lines).encode())


def _no_follow_tree(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            if full.is_symlink():
                raise ValueError(f"symlink in release: {full}")


class Release:
    def __init__(self, root: Path, commit: str, repository: str, expected_digest: str | None):
        self.root = root
        self.commit = commit
        self.repository = repository
        self.started = time.time()
        self._etag_cache: dict[tuple[str, int, int], str] = {}
        self._lock = threading.Lock()
        self._verify(expected_digest)

    def _verify(self, expected_digest: str | None) -> None:
        if not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("release root must be a real directory")
        _no_follow_tree(self.root)
        marker_path = self.root / "release-marker.json"
        if not marker_path.is_file() or marker_path.is_symlink():
            raise ValueError("release-marker.json missing")
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        if marker.get("commit") != self.commit:
            raise ValueError(f"marker commit {marker.get('commit')} != {self.commit}")
        if marker.get("repository") != self.repository:
            raise ValueError("marker repository mismatch")
        index = self.root / "index.html"
        if not index.is_file() or index.is_symlink() or index.stat().st_size == 0:
            raise ValueError("index.html missing or empty")
        digest = root_digest(self.root)
        if expected_digest and digest != expected_digest:
            raise ValueError(f"release digest {digest} != expected {expected_digest}")
        self.digest = digest
        self.file_count = sum(len(f) for _, _, f in os.walk(self.root))

    def etag(self, path: Path) -> str:
        st = path.stat()
        key = (str(path), st.st_size, st.st_mtime_ns)
        with self._lock:
            cached = self._etag_cache.get(key)
            if cached:
                return cached
        value = '"' + sha256_file(path)[:32] + '"'
        with self._lock:
            self._etag_cache[key] = value
        return value

    def cache_control(self, path: Path) -> str:
        if HASHED_ASSET.search(path.name):
            return "public, max-age=31536000, immutable"
        if path.name in {"index.html", "release-marker.json", "service-worker.js"}:
            return "no-cache"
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
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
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

    def _resolve(self, path: str) -> Path | None:
        """Map a URL path to a file inside the release root.

        Returns None only when the path is simply absent. Raises UnsafePath for
        traversal, symlink escapes, blocked administrative segments and control
        characters, so the SPA fallback can never mask an attack as index.html.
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
        cursor = self.release.root
        for part in parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise UnsafePath()
        try:
            resolved = cursor.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        try:
            resolved.relative_to(self.release.root.resolve())
        except ValueError:
            raise UnsafePath() from None
        return resolved

    def _serve_file(self, path: Path, started: float, head_only: bool) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            self._send_error_json(404, "not found", started)
            return
        ctype = TEXT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        cache = self.release.cache_control(path)
        etag = self.release.etag(path)
        if_match = self.headers.get("If-None-Match")
        if if_match and etag in if_match:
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
                self.end_headers()
                self._log(416, 0, started)
                return
        if_range = self.headers.get("If-Range")
        if if_range and if_range != etag and if_range != self.headers.get("Last-Modified"):
            status, start, end = 200, 0, size - 1
        length = end - start + 1
        self.send_response(status)
        self._common_headers(length, ctype, cache if status == 200 else "private, max-age=0, must-revalidate")
        self.send_header("ETag", etag)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.date_time_string(path.stat().st_mtime))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only or status == 304:
            self._log(status, 0, started)
            return
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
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

    def _handle(self, head_only: bool) -> None:
        started = time.time()
        try:
            parts = urlsplit(self.path)
            path = unquote(parts.path, errors="strict")
        except (UnicodeDecodeError, ValueError):
            self._send_error_json(400, "bad request path", started)
            return
        if parts.query:
            # Queries do not change the resource identity for static hosting.
            pass
        if path.rstrip("/") == "/healthz":
            body = json.dumps({
                "status": "ok", "ready": True, "app": self.app,
                "commit": self.release.commit, "digest": self.release.digest,
                "files": self.release.file_count, "uptime_s": round(time.time() - self.release.started, 3),
            }, separators=(",", ":")).encode()
            self.send_response(200)
            self._common_headers(len(body), "application/json; charset=utf-8", "no-store")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            self._log(200, 0 if head_only else len(body), started)
            return
        try:
            resolved = self._resolve(path)
        except UnsafePath:
            self._send_error_json(404, "not found", started)
            return
        if resolved is not None and resolved.is_dir():
            index = resolved / "index.html"
            if not index.is_file():
                self._send_error_json(404, "not found", started)
                return
            resolved = index
        if resolved is not None and resolved.is_file():
            self._serve_file(resolved, started, head_only)
            return
        # SPA fallback only for document navigations without an asset extension.
        looks_like_asset = bool(re.search(r"\.[a-zA-Z0-9]{1,8}$", path.split("?")[0]))
        if self.allow_spa and not looks_like_asset and "text/html" in (
            self.headers.get("Accept") or "text/html"
        ):
            index = self.release.root / "index.html"
            if index.is_file():
                self._serve_file(index, started, head_only)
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
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        release = Release(args.root, args.expected_commit, args.repository,
                         args.expected_digest or None)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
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