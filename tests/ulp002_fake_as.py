"""A tiny MCP/OAuth fake for ULP-002 consumer tests.

It implements just enough of Monolithic0de's OAuth/MCP surface to exercise a
VPS consumer: refresh token grant, lease session begin/end/status/inspect, and
whoami. It is not an authority and must not be used in production.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeUlpServer:
    def __init__(self, deny_begin: bool = False):
        self.deny_begin = deny_begin
        self.access_token = "fake-access-token"
        self.refresh_token = "fake-refresh-token"
        self.events: list[dict[str, Any]] = []
        self.lease: dict[str, Any] | None = None
        self.session: dict[str, Any] | None = None
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}" if self._httpd else ""

    def start(self) -> "FakeUlpServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: str) -> None:
                pass

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode() if length else ""
                if self.path == "/oauth/token":
                    form = dict(
                        part.split("=", 1) for part in raw.split("&") if "=" in part
                    )
                    if form.get("grant_type") != "refresh_token":
                        return self._send(400, {"error": "unsupported_grant_type"})
                    if form.get("refresh_token") != outer.refresh_token:
                        return self._send(400, {"error": "invalid_grant"})
                    outer.events.append({"event": "token_refresh"})
                    return self._send(200, {
                        "access_token": outer.access_token,
                        "refresh_token": outer.refresh_token,
                        "expires_in": 300,
                        "token_type": "Bearer",
                    })
                if self.path != "/mcp":
                    return self._send(404, {"error": "not found"})
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {outer.access_token}":
                    return self._send(401, {"error": "unauthorized"})
                try:
                    body = json.loads(raw)
                except json.JSONDecodeError:
                    return self._send(400, {"error": "bad json"})
                if body.get("method") != "tools/call":
                    return self._send(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
                name = body.get("params", {}).get("name")
                args = body.get("params", {}).get("arguments") or {}
                if name == "ulp_lease_session_begin":
                    if outer.deny_begin:
                        return self._send(200, {
                            "jsonrpc": "2.0",
                            "id": body.get("id"),
                            "result": {
                                "isError": True,
                                "structuredContent": {
                                    "error": {"code": "lease_denied", "message": "denied by test"},
                                },
                            },
                        })
                    now = time.time()
                    outer.lease = {
                        "id": f"lease-{len(outer.events) + 1}",
                        "fencing": 1,
                        "scope": args.get("scope"),
                        "revision": args.get("revision"),
                        "operations": args.get("operations") or [],
                        "state": "active",
                        "issuedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                        "expiresAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 600)),
                    }
                    outer.session = {
                        "id": f"session-{len(outer.events) + 1}",
                        "state": "active",
                        "leaseId": outer.lease["id"],
                    }
                    outer.events.append({"event": "begin", "lease": outer.lease, "session": outer.session})
                    return self._send(200, {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {
                            "structuredContent": {
                                "lease": outer.lease,
                                "session": outer.session,
                            },
                        },
                    })
                if name == "ulp_lease_session_end":
                    if outer.session is not None:
                        outer.session["state"] = "ended"
                    if outer.lease is not None:
                        outer.lease["state"] = "released"
                    outer.events.append({"event": "end", "args": args})
                    return self._send(200, {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {"structuredContent": {"session": outer.session, "lease": outer.lease}},
                    })
                if name == "ulp_lease_session_status":
                    return self._send(200, {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {"structuredContent": {"session": outer.session, "lease": outer.lease}},
                    })
                if name == "ulp_lease_inspect":
                    return self._send(200, {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {"structuredContent": {"lease": outer.lease}},
                    })
                if name == "ulp_whoami":
                    return self._send(200, {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {
                            "principal": "test:principal",
                            "delegations": [],
                        },
                    })
                return self._send(200, {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"isError": True, "structuredContent": {"error": f"unknown tool {name}"}},
                })

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None