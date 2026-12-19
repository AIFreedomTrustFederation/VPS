"""Stdlib-only ULP-002 client for VPS consumers.

This is a client, not an authority. It authenticates with an OAuth refresh
token, calls the Monolithic0de MCP surface, and wraps protected work in a
600-second lease session that renews server-side after 300s and is released
on exit, revocation, expiry or max lifetime. The consumer never executes a
protected operation without a lease; the AS remains authoritative.

Credentials: pass a refresh token (or access token) directly, or set
ULP002_TOKEN_FILE to a 0600 file containing a JSON object with
``refresh_token`` and optionally ``access_token``/``expires_at``. The client
persists rotated refresh tokens atomically. Never log tokens.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional


class UlpError(Exception):
    def __init__(self, message: str, status: int | None = None, detail: Any = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class ToolError(UlpError):
    pass


def _read_token_file(path: str) -> dict[str, Any]:
    p = Path(path)
    st = p.stat()
    if st.st_mode & 0o077:
        raise UlpError(f"token file {path} is not private (mode {st.st_mode:o})")
    return json.loads(p.read_text(encoding="utf-8"))


def _write_token_file(path: str, data: Mapping[str, Any]) -> None:
    p = Path(path)
    tmp = p.with_suffix(p.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


class LeaseSession:
    def __init__(self, client: "UlpClient", begun: Mapping[str, Any]):
        self.client = client
        self.begun = dict(begun)
        self.lease = dict(begun.get("lease") or {})
        self.session = dict(begun.get("session") or {})
        self.released = False
        self.release_error: Exception | None = None

    def end(self, reason: str = "work_complete") -> bool:
        if self.released:
            return True
        try:
            self.client.call_tool(
                "ulp_lease_session_end",
                {"sessionId": self.session.get("id"), "reason": reason},
            )
            self.released = True
            return True
        except Exception as exc:  # noqa: BLE001 - recorded, not swallowed silently
            self.release_error = exc
            return False


class UlpClient:
    def __init__(
        self,
        base_url: str,
        client_id: str | None = None,
        refresh_token: str | None = None,
        access_token: str | None = None,
        token_path: str | None = None,
        timeout: float = 30.0,
        http=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.refresh_token = refresh_token
        self.access_token = access_token
        self.token_path = token_path
        self.timeout = timeout
        self._http = http or urllib.request.build_opener()
        self._expires_at = 0.0
        if token_path:
            data = _read_token_file(token_path)
            self.client_id = self.client_id or data.get("client_id")
            self.refresh_token = self.refresh_token or data.get("refresh_token")
            self.access_token = self.access_token or data.get("access_token")
            self._expires_at = float(data.get("expires_at") or 0)

    # -- transport ---------------------------------------------------------
    def _post_form(self, path: str, form: Mapping[str, str]) -> tuple[int, dict[str, Any], str]:
        body = urllib.parse.urlencode(form).encode()
        req = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._http.open(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return status, parsed, raw

    def _post_json(self, path: str, payload: Mapping[str, Any], token: str | None) -> tuple[int, dict[str, Any], str]:
        data = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method="POST")
        try:
            with self._http.open(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return status, parsed, raw

    def _ensure_token(self) -> str:
        if self.access_token and time.time() < self._expires_at - 30:
            return self.access_token
        if not self.refresh_token:
            raise UlpError("no usable access token and no refresh token")
        status, parsed, raw = self._post_form("/oauth/token", {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id or "",
        })
        if status != 200 or not parsed.get("access_token"):
            raise UlpError(f"token refresh failed: {status} {raw[:500]}", status, parsed)
        self.access_token = parsed["access_token"]
        self.refresh_token = parsed.get("refresh_token") or self.refresh_token
        expires_in = int(parsed.get("expires_in") or 300)
        self._expires_at = time.time() + expires_in
        if self.token_path:
            _write_token_file(self.token_path, {
                "client_id": self.client_id,
                "refresh_token": self.refresh_token,
                "access_token": self.access_token,
                "expires_at": self._expires_at,
            })
        return self.access_token

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        token = self._ensure_token()
        body = {
            "jsonrpc": "2.0",
            "id": secrets.randbelow(1 << 31),
            "method": "tools/call",
            "params": {"name": name, "arguments": dict(arguments or {})},
        }
        status, parsed, raw = self._post_json("/mcp", body, token)
        if status == 401:
            # One refresh retry; a still-invalid token is fatal (fail closed).
            self.access_token = None
            token = self._ensure_token()
            status, parsed, raw = self._post_json("/mcp", body, token)
        if status != 200:
            raise UlpError(f"MCP {name} failed: {status} {raw[:500]}", status, parsed)
        if "error" in parsed:
            raise UlpError(f"MCP {name} error: {parsed['error']}", status, parsed)
        result = parsed.get("result")
        if not isinstance(result, dict):
            raise UlpError(f"MCP {name} returned no result: {raw[:500]}", status, parsed)
        if result.get("isError"):
            raise ToolError(f"tool {name} failed", 200, result.get("structuredContent"))
        return result.get("structuredContent", {})

    # -- OAuth/MCP primitives ------------------------------------------------
    def whoami(self) -> dict[str, Any]:
        return self.call_tool("ulp_whoami", {})

    def lease_session_begin(
        self,
        scope: str,
        revision: str,
        operations: Iterable[str],
        executing: bool = True,
        parent_lease_id: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "scope": scope,
            "revision": revision,
            "operations": sorted(set(operations)),
            "executing": executing,
        }
        if parent_lease_id:
            args["parentLeaseId"] = parent_lease_id
        return self.call_tool("ulp_lease_session_begin", args)

    def lease_session_end(self, session_id: str, reason: str = "work_complete") -> dict[str, Any]:
        return self.call_tool("ulp_lease_session_end", {"sessionId": session_id, "reason": reason})

    def lease_session_status(self, session_id: str) -> dict[str, Any]:
        return self.call_tool("ulp_lease_session_status", {"sessionId": session_id})

    @contextlib.contextmanager
    def lease_session(
        self,
        scope: str,
        revision: str,
        operations: Iterable[str],
        executing: bool = True,
        parent_lease_id: str | None = None,
    ):
        """Context manager: automatic 600s lease, server-side renewal, release.

        Yields a LeaseSession. If acquisition fails, the context raises and no
        protected operation runs. If release fails, LeaseSession.release_error
        is set; the lease remains valid only until its 600s expiry and the
        consumer must record that fact (it does not silently claim success).
        """

        begun = self.lease_session_begin(scope, revision, operations, executing=executing,
                                        parent_lease_id=parent_lease_id)
        session = LeaseSession(self, begun)
        try:
            yield session
        finally:
            session.end()

    # -- native repository operations (for VPS/app consumers) ----------------
    def prepare_candidate(
        self,
        repo: str,
        base_revision: str,
        candidate_branch: str,
        files: Mapping[str, str],
        message: str,
        lease: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.call_tool("ulp_repository_prepare_candidate", {
            "repo": repo,
            "baseRevision": base_revision,
            "candidateBranch": candidate_branch,
            "files": dict(files),
            "message": message,
            "leaseId": lease["id"],
            "fencing": int(lease["fencing"]),
            "scope": lease["scope"],
        })

    def execute_candidate(
        self,
        repo: str,
        target_branch: str,
        base_revision: str,
        candidate_commit: str,
        lease: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.call_tool("ulp_repository_execute", {
            "repo": repo,
            "targetBranch": target_branch,
            "baseRevision": base_revision,
            "candidateCommit": candidate_commit,
            "leaseId": lease["id"],
            "fencing": int(lease["fencing"]),
            "scope": lease["scope"],
        })

    def readback(
        self,
        repo: str,
        target_branch: str,
        expected_commit: str,
        base_revision: str,
        lease: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.call_tool("ulp_repository_readback", {
            "repo": repo,
            "targetBranch": target_branch,
            "expectedCommit": expected_commit,
            "baseRevision": base_revision,
            "leaseId": lease["id"],
            "fencing": int(lease["fencing"]),
            "scope": lease["scope"],
        })

    def publish_evidence(
        self,
        lease: Mapping[str, Any],
        kind: str,
        digest: str,
        summary: str,
        visibility: str = "public",
    ) -> dict[str, Any]:
        return self.call_tool("ulp_evidence_publish", {
            "leaseId": lease["id"],
            "fencing": int(lease["fencing"]),
            "kind": kind,
            "digest": digest,
            "summary": summary,
            "visibility": visibility,
        })

    def verify_receipt(self, receipt: Mapping[str, Any]) -> dict[str, Any]:
        return self.call_tool("ulp_receipt_verify", {"receipt": receipt})