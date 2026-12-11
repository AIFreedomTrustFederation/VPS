#!/usr/bin/env python3
"""Minimal Kubo HTTP API client for content-addressed ciphertext chunks.

Kubo's administrative API is bound to loopback by ops/network and is never
public. This client only talks to a verified local/owned Kubo endpoint.
"""
from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request


class KuboError(RuntimeError):
    pass


class Kubo:
    def __init__(self, api_url: str, timeout: float = 20.0):
        self.api = api_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, data: bytes | None = None, args: dict | None = None) -> bytes:
        url = f"{self.api}/api/v0/{path}"
        if args:
            url += "?" + urllib.parse.urlencode(args)
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise KuboError(f"{path} failed: HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise KuboError(f"{path} unreachable: {exc.reason}") from None

    def add_bytes(self, data: bytes) -> str:
        boundary = "----aift" + secrets.token_hex(8)
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="blob"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{self.api}/api/v0/add?cid-version=1&raw-leaves=true",
            data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read())
            return payload["Hash"]
        except urllib.error.HTTPError as exc:
            raise KuboError(f"add failed: HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise KuboError(f"add unreachable: {exc.reason}") from None

    def cat(self, cid: str) -> bytes:
        return self._post("cat", args={"arg": cid})

    def pin_add(self, cid: str) -> None:
        self._post("pin/add", args={"arg": cid})

    def stat(self, cid: str) -> dict:
        return json.loads(self._post("stat", args={"arg": cid}))