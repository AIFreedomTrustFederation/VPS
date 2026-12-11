#!/usr/bin/env python3
"""Federation application gateway (edge routing and isolation).

Routes by Host to an application's atomic active.json state (port + commit +
digest). The gateway never serves storage, quarantine or administrative APIs,
rate-limits per client, bounds headers and bodies, adds security headers, and
streams responses. WebSocket upgrades are relayed for plaintext edge-to-origin
connections; TLS termination for WebSocket deployments is delegated to a
maintained TLS edge such as Caddy (see docs/federation-cloud.md).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import socketserver
import sys
import threading
from pathlib import Path
import time
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}
RESERVED_HOST_SEGMENTS = {"admin", "storage", "quarantine", "_aift", "internal"}
DEFAULT_CSP = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
    "script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "font-src 'self' data:; connect-src 'self' https://*.aifreedomtrust.com "
    "wss://*.aifreedomtrust.com; manifest-src 'self'; form-action 'self'"
)
MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 8 * 1024 * 1024
CHUNK = 64 * 1024


class TooLarge(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message


def log(event: str, **fields) -> None:
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
    record.update(fields)
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()


class RateLimiter:
    def __init__(self, per_minute: int, burst: int):
        self.per_minute = per_minute
        self.burst = burst
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def allowed(self, key: str) -> bool:
        now = time.time()
        window = now - 60.0
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if t >= window]
            if len(hits) >= self.burst and now - hits[0] < 60.0:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > 10000:
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] >= window}
            return True


class Route:
    def __init__(self, spec: dict):
        self.spec = spec
        self.host = (spec.get("host") or "").lower().lstrip(".")
        self.path_prefix = spec.get("path_prefix") or "/"
        self.blocked = bool(spec.get("blocked"))
        self.origin = spec.get("origin")
        self.state = spec.get("state")
        self.csp = spec.get("csp") or DEFAULT_CSP

    def matches_host(self, host: str) -> bool:
        if not self.host:
            return True
        if self.host.startswith("*."):
            return host.endswith(self.host[1:]) and host != self.host[2:]
        return host == self.host

    def resolve(self) -> tuple[str, int] | None:
        if self.blocked:
            return None
        if self.state:
            try:
                with open(self.state, encoding="utf-8") as f:
                    state = json.load(f)
                port = int(state["port"])
                return ("127.0.0.1", port)
            except (OSError, ValueError, KeyError, TypeError):
                return None
        if self.origin:
            try:
                parts = urlsplit(self.origin)
                return (parts.hostname or "127.0.0.1", parts.port or 80)
            except ValueError:
                return None
        return None


class Gateway:
    def __init__(self, config: dict):
        self.routes = [Route(r) for r in config.get("routes", [])]
        self.default = config.get("default")
        self.limiter = RateLimiter(
            int(config.get("rate_limit", {}).get("per_minute", 240)),
            int(config.get("rate_limit", {}).get("burst", 40)),
        )
        self._lock = threading.Lock()

    def route_for(self, host: str, path: str) -> tuple[Route, tuple[str, int]] | None:
        host = host.lower().split(":")[0]
        if host.split(".")[0] in RESERVED_HOST_SEGMENTS:
            return None
        for route in self.routes:
            if not route.matches_host(host):
                continue
            if not (path == route.path_prefix or path.startswith(route.path_prefix.rstrip("/") + "/")):
                continue
            origin = route.resolve()
            if origin is None:
                return None
            return route, origin
        if self.default:
            route = Route({"origin": self.default, "csp": DEFAULT_CSP})
            origin = route.resolve()
            return (route, origin) if origin else None
        return None


class Handler(socketserver.BaseRequestHandler):
    gateway: Gateway
    tls = False

    def send_raw(self, status: int, headers: list[tuple[str, str]], body: bytes = b"") -> None:
        self.request.sendall(
            f"HTTP/1.1 {status} {self.reason(status)}\r\n".encode()
            + b"".join(f"{k}: {v}\r\n".encode() for k, v in headers)
            + b"\r\n" + body
        )

    @staticmethod
    def reason(status: int) -> str:
        return {
            200: "OK", 204: "No Content", 304: "Not Modified", 400: "Bad Request",
            403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
            411: "Length Required", 413: "Payload Too Large", 429: "Too Many Requests",
            502: "Bad Gateway", 503: "Service Unavailable", 431: "Request Header Fields Too Large",
        }.get(status, "Unknown")

    def error(self, status: int, message: str, extra: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps({"error": message, "status": status}).encode()
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ] + (extra or [])
        self.send_raw(status, headers, body if self.command != "HEAD" else b"")

    def read_request(self) -> tuple[str, str, str, list[tuple[str, str]], bytes]:
        data = b""
        while b"\r\n\r\n" not in data and len(data) < MAX_HEADER_BYTES:
            chunk = self.request.recv(4096)
            if not chunk:
                raise ConnectionError("client closed")
            data += chunk
        if b"\r\n\r\n" not in data:
            raise TooLarge(431, "header fields too large")
        head, rest = data.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
        headers: list[tuple[str, str]] = []
        header_bytes = len(head)
        for line in lines[1:]:
            if ":" not in line:
                raise TooLarge(400, "malformed header")
            key, value = line.split(":", 1)
            headers.append((key.strip(), value.strip()))
            header_bytes += len(line) + 2
        if header_bytes > MAX_HEADER_BYTES:
            raise TooLarge(431, "header fields too large")
        header_map = {k.lower(): v for k, v in headers}
        if header_map.get("connect") and "upgrade" not in header_map["connect"].lower():
            pass
        if header_map.get("transfer-encoding", "").lower() == "chunked":
            body = self.read_chunked(rest)
        else:
            length = int(header_map.get("content-length") or 0)
            if length > MAX_BODY_BYTES:
                raise TooLarge(413, "request body too large")
            while len(rest) < length:
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                rest += chunk
            body = rest[:length]
        return method, target, "HTTP/1.1", headers, body

    def read_chunked(self, rest: bytes) -> bytes:
        chunks = []
        total = 0
        while True:
            while b"\r\n" not in rest:
                chunk = self.request.recv(65536)
                if not chunk:
                    raise ConnectionError("client closed")
                rest += chunk
            line, rest = rest.split(b"\r\n", 1)
            size = int(line.split(b";")[0], 16)
            if size == 0:
                while b"\r\n" not in rest:
                    rest += self.request.recv(65536)
                return b"".join(chunks)
            total += size
            if total > MAX_BODY_BYTES:
                raise TooLarge(413, "request body too large")
            while len(rest) < size + 2:
                rest += self.request.recv(65536)
            chunks.append(rest[:size])
            rest = rest[size + 2:]

    def handle(self) -> None:
        started = time.time()
        self.command = "GET"
        try:
            method, target, _version, headers, body = self.read_request()
        except TooLarge as exc:
            self.error(exc.status, exc.message)
            return
        except (ConnectionError, ValueError):
            return
        self.command = method
        parts = urlsplit(target)
        path = parts.path or "/"
        host = next((v for k, v in headers if k.lower() == "host"), "")
        self.original_host = host
        if path == "/gateway-healthz":
            self.send_raw(200, [("Content-Type", "application/json"),
                               ("Content-Length", "2"), ("Cache-Control", "no-store")],
                          b"ok")
            return
        resolved = self.server.gateway.route_for(host, path)
        if resolved is None:
            self.error(404, "no route")
            return
        route, (up_host, up_port) = resolved
        self.route = route
        if not self.server.gateway.limiter.allowed(self.client_address[0] if self.client_address else "unknown"):
            self.error(429, "rate limit exceeded", [("Retry-After", "60")])
            return
        hmap = {k.lower(): v for k, v in headers}
        is_ws = "upgrade" in hmap.get("connection", "").lower() and "websocket" in hmap.get("upgrade", "").lower()
        log("route", host=host, path=path, origin=f"{up_host}:{up_port}", ws=is_ws)
        try:
            if is_ws:
                self.websocket_upstream(route, (up_host, up_port), method, target, headers, body)
            else:
                self.http_upstream(route, (up_host, up_port), method, target, headers, body)
        except (HTTPException, OSError) as exc:
            log("upstream_error", host=host, path=path, error=str(exc))
            self.error(502, "bad gateway")
        log("proxy", host=host, path=path, status=getattr(self, "_status", 200),
            ms=round((time.time() - started) * 1000, 1))

    def forward_headers(self, headers: list[tuple[str, str]], host: str, client_ip: str) -> dict[str, str]:
        result = {}
        for key, value in headers:
            lower = key.lower()
            if lower in HOP_BY_HOP or lower in {"host", "content-length"}:
                continue
            result[lower] = value
        result["host"] = host
        result["x-forwarded-for"] = client_ip
        result["x-forwarded-proto"] = "https" if self.tls else "http"
        result["x-forwarded-host"] = host
        return result

    def http_upstream(self, route: Route, upstream: tuple[str, int], method: str, target: str,
                      headers: list[tuple[str, str]], body: bytes) -> None:
        host, port = upstream
        conn = HTTPConnection(host, port, timeout=30)
        fwd = self.forward_headers(headers, self.original_host, self.client_address[0] if self.client_address else "")
        if body:
            fwd["content-length"] = str(len(body))
        conn.request(method, target, body=body or None, headers=fwd)
        resp = conn.getresponse()
        self._status = resp.status
        self._relay_response(resp, route.csp, method)
        conn.close()

    def _relay_response(self, resp, csp: str, method: str) -> None:
        headers = []
        for key, value in resp.getheaders():
            lower = key.lower()
            if lower in HOP_BY_HOP or lower in {"content-length", "transfer-encoding"}:
                continue
            headers.append((key, value))
        headers.append(("X-Content-Type-Options", "nosniff"))
        headers.append(("X-Frame-Options", "DENY"))
        headers.append(("Referrer-Policy", "strict-origin-when-cross-origin"))
        headers.append(("Content-Security-Policy", csp))
        if resp.status in (204, 304) or method == "HEAD":
            self.send_raw(resp.status, headers + [("Content-Length", "0")])
            return
        if resp.chunked:
            headers.append(("Transfer-Encoding", "chunked"))
            self.request.sendall(
                f"HTTP/1.1 {resp.status} {self.reason(resp.status)}\r\n".encode()
                + b"".join(f"{k}: {v}\r\n".encode() for k, v in headers) + b"\r\n"
            )
            read = getattr(resp, "read1", resp.read)
            while True:
                chunk = read(CHUNK)
                if not chunk:
                    break
                self.request.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.request.sendall(b"0\r\n\r\n")
            return
        length = int(resp.getheader("Content-Length") or 0)
        headers.append(("Content-Length", str(length)))
        self.request.sendall(
            f"HTTP/1.1 {resp.status} {self.reason(resp.status)}\r\n".encode()
            + b"".join(f"{k}: {v}\r\n".encode() for k, v in headers) + b"\r\n"
        )
        read = getattr(resp, "read1", resp.read)
        remaining = length
        while remaining > 0:
            chunk = read(min(CHUNK, remaining))
            if not chunk:
                break
            self.request.sendall(chunk)
            remaining -= len(chunk)

    def websocket_upstream(self, route: Route, upstream: tuple[str, int], method: str, target: str,
                           headers: list[tuple[str, str]], body: bytes) -> None:
        host, port = upstream
        conn = HTTPConnection(host, port, timeout=30)
        fwd = self.forward_headers(headers, self.original_host, self.client_address[0] if self.client_address else "")
        conn.request(method, target, body=body or None, headers=fwd)
        resp = conn.getresponse()
        if resp.status != 101:
            self._status = resp.status
            self._relay_response(resp, route.csp, method)
            conn.close()
            return
        sock = conn.sock
        # http.client consumed the 101 head; relay it verbatim before splicing.
        head = [f"HTTP/1.1 {resp.status} {self.reason(resp.status)}"]
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP:
                continue
            head.append(f"{key}: {value}")
        self.request.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
        self.request.settimeout(None)
        sock.settimeout(None)
        log("websocket_open", host=self.original_host, path=urlsplit(target).path)
        threads = [
            threading.Thread(target=self._pump, args=(self.request, sock), daemon=True),
            threading.Thread(target=self._pump, args=(sock, self.request), daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3600)
        conn.close()

    @staticmethod
    def _pump(src, dst) -> None:
        try:
            while True:
                chunk = src.recv(65536)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Federation application gateway")
    p.add_argument("--config", required=True, type=Path)
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--tls-cert", type=Path)
    p.add_argument("--tls-key", type=Path)
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        gateway = Gateway(config)
    except (OSError, ValueError, KeyError) as exc:
        sys.stderr.write(json.dumps({"event": "config_invalid", "error": str(exc)}) + "\n")
        return 2
    httpd = Server((args.bind, args.port), Handler)
    httpd.gateway = gateway
    Handler.tls = bool(args.tls_cert and args.tls_key)
    Handler.original_host = ""
    if args.tls_cert and args.tls_key:
        import ssl

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.tls_cert, args.tls_key)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    sys.stdout.write(json.dumps({"event": "ready", "bind": args.bind, "port": args.port,
                                "tls": bool(args.tls_cert)}) + "\n")
    sys.stdout.flush()
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())