import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cortex"))
import serve  # noqa: E402

GATEWAY = Path(__file__).resolve().parent / "gateway.py"
SERVE = Path(__file__).resolve().parent.parent / "cortex" / "serve.py"
REPO = "AIFreedomTrustFederation/c-848263"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_bundle(root: Path, commit: str, label: str) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(
        f"<!doctype html><div id='root'>{label}</div><script src='/app.js'></script>"
    )
    (root / "app.js").write_text(f"/* {label} */\n")
    (root / "release-marker.json").write_text(json.dumps({"commit": commit, "repository": REPO}))
    return root, serve.root_digest(root)


def start_origin(root: Path, port: int, commit: str, digest: str, app: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(SERVE), "--root", str(root), "--port", str(port),
         "--bind", "127.0.0.1", "--expected-commit", commit, "--expected-digest", digest,
         "--app", app],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def wait_port(port: int, timeout=8) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"port {port} did not open")


class WSEchoServer:
    """Minimal RFC6455 echo server (server frames unmasked), no dependencies."""

    def __init__(self, port: int):
        self.port = port
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.listen(5)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _recv_exact(conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("eof")
            buf += chunk
        return buf

    def _handle(self, conn) -> None:
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            headers = {}
            for line in data.decode().split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.lower()] = v.strip()
            key = headers["sec-websocket-key"]
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            conn.sendall(
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
            )
            while True:
                b1, b2 = self._recv_exact(conn, 2)
                opcode = b1 & 0x0F
                masked = b2 & 0x80
                length = b2 & 0x7F
                if length == 126:
                    length = int.from_bytes(self._recv_exact(conn, 2), "big")
                elif length == 127:
                    length = int.from_bytes(self._recv_exact(conn, 8), "big")
                mask = self._recv_exact(conn, 4) if masked else b"\x00\x00\x00\x00"
                payload = self._recv_exact(conn, length)
                if masked:
                    payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
                if opcode == 0x8:
                    break
                if opcode in (0x1, 0x2):
                    conn.sendall(bytes([0x80 | opcode]) + bytes([len(payload)]) + payload)
        except (ConnectionError, OSError, KeyError, ValueError):
            pass
        finally:
            conn.close()


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.port_a = free_port()
        self.port_b = free_port()
        self.port_gw = free_port()
        self.port_ws = free_port()
        self.commit_a = "a" * 40
        self.commit_b = "b" * 40
        self.bundle_a, self.digest_a = make_bundle(self.root / "a", self.commit_a, "ORIGIN-A")
        self.bundle_b, self.digest_b = make_bundle(self.root / "b", self.commit_b, "ORIGIN-B")
        self.origin_a = start_origin(self.bundle_a, self.port_a, self.commit_a, self.digest_a, "app-a")
        self.origin_b = start_origin(self.bundle_b, self.port_b, self.commit_b, self.digest_b, "app-b")
        self.addCleanup(self._kill, self.origin_a)
        self.addCleanup(self._kill, self.origin_b)
        wait_port(self.port_a)
        wait_port(self.port_b)

        self.state = self.root / "runtime" / "apps" / "cortex" / "active.json"
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({
            "app": "cortex", "port": self.port_a, "commit": self.commit_a,
            "digest": self.digest_a, "bundle": str(self.bundle_a),
        }))
        self.config = self.root / "gateway.json"
        self.config.write_text(json.dumps({
            "routes": [
                {"host": "cortex.test", "state": str(self.state)},
                {"host": "app2.test", "origin": f"http://127.0.0.1:{self.port_b}"},
                {"host": "admin.test", "origin": f"http://127.0.0.1:{self.port_b}", "blocked": True},
            ],
            "default": f"http://127.0.0.1:{self.port_a}",
            "rate_limit": {"per_minute": 100000, "burst": 100000},
        }))
        self.gw = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(self.config),
             "--port", str(self.port_gw), "--bind", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._kill, self.gw)
        wait_port(self.port_gw)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def request(self, path, host="cortex.test", method="GET", headers=None, body=None):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port_gw, timeout=10)
        hdrs = {"Host": host, **(headers or {})}
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        result = (resp.status, dict(resp.getheaders()), data)
        conn.close()
        return result

    def test_routes_by_host_to_active_state(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"ORIGIN-A", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])

    def test_second_route_and_blocked_admin(self):
        status, _, body = self.request("/", host="app2.test")
        self.assertEqual(status, 200)
        self.assertIn(b"ORIGIN-B", body)
        for host in ("admin.test", "storage.test", "quarantine.test"):
            status, _, body = self.request("/anything", host=host)
            self.assertEqual(status, 404, host)
            self.assertNotIn(b"ORIGIN-B", body)

    def test_state_missing_is_not_found(self):
        self.state.unlink()
        status, _, _ = self.request("/")
        self.assertEqual(status, 404)

    def test_upstream_down_is_502(self):
        self.state.write_text(json.dumps({"port": self.port_a + 1, "commit": self.commit_a}))
        status, _, body = self.request("/")
        self.assertEqual(status, 502)
        self.assertIn(b"bad gateway", body.lower())

    def test_rate_limit(self):
        cfg = json.loads(self.config.read_text())
        cfg["rate_limit"] = {"per_minute": 1000, "burst": 3}
        strict = self.root / "strict.json"
        strict.write_text(json.dumps(cfg))
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(strict), "--port", str(port),
             "--bind", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._kill, proc)
        wait_port(port)
        import http.client

        codes = []
        for _ in range(6):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/", headers={"Host": "cortex.test"})
            resp = conn.getresponse()
            resp.read()
            codes.append(resp.status)
            conn.close()
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertTrue(all(c == 429 for c in codes[3:]), codes)

    def test_oversized_headers(self):
        import socket

        with socket.create_connection(("127.0.0.1", self.port_gw), timeout=5) as s:
            s.sendall(b"GET / HTTP/1.1\r\nHost: cortex.test\r\nX-Pad: " + b"A" * 20000 + b"\r\n\r\n")
            data = s.recv(4096)
        self.assertTrue(data.startswith(b"HTTP/1.1 431"), data[:80])

    def test_oversized_body(self):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port_gw, timeout=5)
        # Declare an oversized body without sending it: the gateway must reject
        # before reading it, so this cannot hang.
        conn.request("POST", "/", body=None,
                     headers={"Host": "cortex.test", "Content-Type": "application/octet-stream",
                              "Content-Length": str(9 * 1024 * 1024)})
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 413)
        self.assertIn(b"too large", body.lower())
        conn.close()

    def test_websocket_relay(self):
        echo = WSEchoServer(self.port_ws)
        self.addCleanup(echo._sock.close)
        cfg = json.loads(self.config.read_text())
        cfg["routes"].append({"host": "ws.test", "origin": f"http://127.0.0.1:{self.port_ws}"})
        cfg_path = self.root / "ws.json"
        cfg_path.write_text(json.dumps(cfg))
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(cfg_path), "--port", str(port),
             "--bind", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._kill, proc)
        wait_port(port)

        def handshake():
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            key = base64.b64encode(b"0123456789abcdef").decode()
            lines = [
                "GET /ws HTTP/1.1",
                "Host: ws.test",
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Key: " + key,
                "Sec-WebSocket-Version: 13",
            ]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            data = b""
            while b"\r\n\r\n" not in data:
                data += sock.recv(4096)
            assert b"101" in data.split(b"\r\n")[0], data[:100]
            return sock

        def send_text(sock, text):
            payload = text.encode()
            mask = b"abcd"
            masked = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            sock.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + masked)

        def recv_text(sock):
            b1, b2 = self._recv(sock, 2)
            length = b2 & 0x7F
            if length == 126:
                length = int.from_bytes(self._recv(sock, 2), "big")
            elif length == 127:
                length = int.from_bytes(self._recv(sock, 8), "big")
            return self._recv(sock, length).decode()

        sock = handshake()
        try:
            send_text(sock, "hello federation")
            self.assertEqual(recv_text(sock), "hello federation")
        finally:
            sock.close()

    @staticmethod
    def _recv(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise AssertionError("eof")
            buf += chunk
        return buf

    def test_streaming_is_not_buffered(self):
        import http.server
        import socketserver

        class Slow(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "200")
                self.end_headers()
                self.wfile.write(b"0123456789" * 10)
                self.wfile.flush()
                time.sleep(1.5)
                self.wfile.write(b"abcdefghij" * 10)
                self.wfile.flush()

            def log_message(self, *args):
                pass

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Slow) as server:
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cfg = json.loads(self.config.read_text())
            cfg["routes"] = [{"host": "slow.test", "origin": f"http://127.0.0.1:{port}"}]
            cfg_path = self.root / "slow.json"
            cfg_path.write_text(json.dumps(cfg))
            gw_port = free_port()
            proc = subprocess.Popen(
                [sys.executable, str(GATEWAY), "--config", str(cfg_path), "--port", str(gw_port),
                 "--bind", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.addCleanup(self._kill, proc)
            wait_port(gw_port)
            import http.client

            conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
            started = time.time()
            conn.request("GET", "/", headers={"Host": "slow.test"})
            resp = conn.getresponse()
            first = resp.read(100)
            elapsed = time.time() - started
            self.assertEqual(resp.status, 200)
            self.assertEqual(len(first), 100)
            self.assertLess(elapsed, 1.4, "gateway buffered the response instead of streaming")
            rest = resp.read()
            self.assertEqual(len(rest), 100)
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)