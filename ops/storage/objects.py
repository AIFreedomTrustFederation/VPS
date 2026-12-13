#!/usr/bin/env python3
"""Federation object storage (provider-neutral, native process).

Per-object AES-256-GCM encryption with a per-object data key sealed to the
server master secret; ciphertext chunks and ciphertext digests are on disk and
plaintext is never persisted. API: upload/download/range/resumable uploads,
metadata, pins, quotas, retention/expiration, authorized deletion, replication
to enrolled peers, bounded repair, integrity challenges, node enrollment and
revocation.

Legacy object identifiers are SHA-256 of plaintext. The opt-in tenant-v1
endpoint uses domain-separated tenant/object identities; plaintext SHA-256
remains an integrity reference, not a credential. Kubo/IPFS can be used as the content-addressed backend by
publishing ciphertext CIDs through the existing ops/network module; this service
remains the authorization/encryption envelope. Kubo RPC is never public.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import base64
from nacl.public import PrivateKey, PublicKey, SealedBox

try:
    from .kubo import Kubo
except ImportError:  # executed as a script
    from kubo import Kubo

CHUNK_SIZE = 256 * 1024
MAX_OBJECT = 2 * 1024 * 1024 * 1024
MAX_BODY = MAX_OBJECT
SHA256_RE = re.compile(r"[a-f0-9]{64}\Z")
AAD = b"aift-object-v1"


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tenant_object_id(tenant: str, digest: str) -> str:
    """Domain-separated tenant identity; plaintext SHA-256 remains integrity only."""
    if not isinstance(tenant, str) or not tenant or not SHA256_RE.fullmatch(digest):
        raise ValueError("invalid tenant identity")
    subject = json.dumps([tenant, digest], ensure_ascii=True, separators=(",", ":")).encode()
    return sha256_bytes(b"aift.tenant-object.v1\x00" + subject)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
        os.replace(tmp, path)
    finally:
        if fd != -1:
            os.close(fd)
        Path(tmp).unlink(missing_ok=True)


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def wrap_key(public_key_b64: str, dek: bytes) -> str:
    """Seal a data key to a node X25519 public key (libsodium SealedBox)."""
    return b64e(SealedBox(PublicKey(b64d(public_key_b64))).encrypt(dek))


def unwrap_key(private_key_b64: str, wrapped_b64: str) -> bytes:
    return SealedBox(PrivateKey(b64d(private_key_b64))).decrypt(b64d(wrapped_b64))


def load_or_create_node_key(path: Path) -> tuple[str, str]:
    """Return (private_b64, public_b64) for a dedicated owner-only node key."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("node key path must be a regular file")
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise ValueError("node key file must be owner-only (0600)")
        private = json.loads(path.read_text())["private_key"]
        PrivateKey(b64d(private))  # validate before use
        return private, b64e(bytes(PrivateKey(b64d(private)).public_key))
    private = b64e(os.urandom(32))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        json.dump({"private_key": private}, stream)
    return private, b64e(bytes(PrivateKey(b64d(private)).public_key))


class Store:
    def __init__(self, root: Path, node_id: str, peers: list[str], quota_bytes: int,
                 tokens: dict[str, dict], node_key_file: Path, kubo_api: str | None = None):
        self.root = root
        self.node_id = node_id
        self.peers = [p.rstrip("/") for p in peers if p and p != node_id]
        self.quota_bytes = quota_bytes
        self.tokens = tokens  # sha256(token) -> {tenant, quota?, write?, admin?}
        self.node_private, self.node_public = load_or_create_node_key(Path(node_key_file))
        self.kubo = Kubo(kubo_api) if kubo_api else None
        self.tenant_keys: dict[str, bytes] = {}
        self.broken_tenants: set[str] = set()
        self.peer_keys: dict[str, str] = {}
        self.peer_nodes: dict[str, str] = {}
        self.lock = threading.RLock()
        self.uploads: dict[str, dict] = {}
        (root / "objects").mkdir(parents=True, exist_ok=True)
        (root / "uploads").mkdir(exist_ok=True)
        (root / "tenants").mkdir(exist_ok=True)
        peers_file = root / "peers.json"
        if peers_file.is_file():
            try:
                stored = json.loads(peers_file.read_text()).get("peers", [])
                self.peers = [p for p in (stored or peers) if p and p != node_id]
            except ValueError:
                pass
        keys_file = root / "peer_keys.json"
        if keys_file.is_file():
            try:
                blob = json.loads(keys_file.read_text())
                self.peer_keys = blob.get("keys", {})
                self.peer_nodes = blob.get("nodes", {})
            except ValueError:
                self.peer_keys = {}
                self.peer_nodes = {}
        self._load_keys()

    def _load_keys(self) -> None:
        for path in (self.root / "tenants").glob("*.json"):
            try:
                blob = json.loads(path.read_text())
                self.tenant_keys[path.stem] = unwrap_key(self.node_private, blob["wrapped"])
            except (ValueError, KeyError, TypeError):
                self.broken_tenants.add(path.stem)

    def tenant_key(self, tenant: str) -> bytes:
        if tenant in self.broken_tenants:
            raise ValueError("tenant key cannot be unwrapped with this node key")
        key = self.tenant_keys.get(tenant)
        if key is None:
            key = os.urandom(32)
            self.tenant_keys[tenant] = key
            atomic_write(self.root / "tenants" / f"{tenant}.json",
                         json.dumps({"wrapped": wrap_key(self.node_public, key)}).encode())
        return key

    def ensure_peer_key(self, peer: str) -> str:
        peer = peer.rstrip("/")
        if peer in self.peer_keys and peer in self.peer_nodes:
            return self.peer_keys[peer]
        req = urllib.request.Request(
            f"{peer}/v1/internal/peer-key",
            headers={"Authorization": f"Bearer {os.environ['AIFT_PEER_TOKEN']}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read())
        public = payload["public_key"]
        PublicKey(b64d(public))  # fail closed on malformed keys
        self.peer_keys[peer] = public
        if payload.get("node"):
            self.peer_nodes[peer] = payload["node"]
        atomic_write(self.root / "peer_keys.json",
                     json.dumps({"keys": self.peer_keys, "nodes": self.peer_nodes},
                                indent=2, sort_keys=True).encode())
        return public

    def authenticate(self, header: str | None) -> dict | None:
        if not header or not header.startswith("Bearer "):
            return None
        digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        spec = self.tokens.get(digest)
        return spec

    def object_dir(self, object_id: str) -> Path:
        return self.root / "objects" / object_id

    def meta(self, object_id: str) -> dict | None:
        path = self.object_dir(object_id) / "meta.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text())
        except ValueError:
            return None

    def put(self, object_id: str, tenant: str, plaintext: bytes, pinned: bool = False,
            expiry: str | None = None) -> dict:
        with self.lock:
            directory = self.object_dir(object_id)
            existing = self.meta(object_id)
            if existing is not None:
                if existing.get("tenant") != tenant or existing.get("sha256") != sha256_bytes(plaintext):
                    raise ValueError("object identity conflict")
                # A replica may have metadata but missing or corrupt chunks.
                # Authenticate the complete stored bytes before quota-free success.
                if existing.get("size") != len(plaintext):
                    raise ValueError("stored object incomplete")
                try:
                    if plaintext:
                        cipher, detail = self._read_context(existing)
                        for index, offset in enumerate(range(0, len(plaintext), CHUNK_SIZE)):
                            stop = min(offset + CHUNK_SIZE, len(plaintext))
                            data = self._read_chunk(object_id, index, cipher, detail)
                            if data != plaintext[offset:stop]:
                                raise ValueError("stored object incomplete")
                except Exception as exc:
                    raise ValueError("stored object incomplete; repair required") from exc
                return existing
            key = self.tenant_key(tenant)
            chunks = [plaintext[i:i + CHUNK_SIZE] for i in range(0, len(plaintext), CHUNK_SIZE)]
            chunk_dir = directory / "chunks"
            chunk_dir.mkdir(parents=True, exist_ok=True)
            detail = []
            for index, chunk in enumerate(chunks):
                nonce = os.urandom(12)
                ct = AESGCM(key).encrypt(nonce, chunk, f"{object_id}:{index}".encode())
                atomic_write(chunk_dir / f"{index:06d}.bin", ct)
                record = {"index": index, "nonce": nonce.hex(),
                          "ciphertext_sha256": sha256_bytes(ct),
                          "plaintext_sha256": sha256_bytes(chunk),
                          "plaintext_size": len(chunk)}
                if self.kubo is not None:
                    cid = self.kubo.add_bytes(ct)
                    self.kubo.pin_add(cid)
                    record["cid"] = cid
                detail.append(record)
            meta = {
                "object_id": object_id, "tenant": tenant, "sha256": sha256_bytes(plaintext),
                "size": len(plaintext), "chunks": len(chunks), "chunk_size": CHUNK_SIZE,
                "cipher": "AES-256-GCM",
                "key_wraps": {self.node_id: wrap_key(self.node_public, key)},
                "created": now(), "expires_at": expiry, "pinned": pinned,
                "replicated_to": [], "chunks_detail": detail,
            }
            atomic_write(directory / "meta.json", json.dumps(meta, indent=2, sort_keys=True).encode())
            return meta

    def _read_context(self, meta: dict) -> tuple[AESGCM, dict]:
        """Prepare one decryption context and chunk index per object read."""
        key = None
        wraps = meta.get("key_wraps", {})
        if self.node_id in wraps:
            try:
                key = unwrap_key(self.node_private, wraps[self.node_id])
            except Exception:
                key = None
        if key is None:
            for wrapped in wraps.values():
                try:
                    key = unwrap_key(self.node_private, wrapped)
                    break
                except Exception:
                    continue
        if key is None:
            raise ValueError("object key unavailable to this node")
        return AESGCM(key), {c["index"]: c for c in meta["chunks_detail"]}

    def _read_chunk(self, object_id: str, index: int, cipher: AESGCM, detail: dict) -> bytes:
        record = detail.get(index)
        if record is None:
            raise ValueError("missing chunk")
        chunk_path = self.object_dir(object_id) / "chunks" / f"{index:06d}.bin"
        if chunk_path.is_file():
            ct = chunk_path.read_bytes()
        elif self.kubo is not None and record.get("cid"):
            ct = self.kubo.cat(record["cid"])
            if sha256_bytes(ct) != record["ciphertext_sha256"]:
                raise ValueError("chunk integrity failure")
            plain = cipher.decrypt(bytes.fromhex(record["nonce"]), ct,
                                   f"{object_id}:{index}".encode())
            atomic_write(chunk_path, ct)
            return plain
        else:
            raise ValueError("missing chunk")
        if sha256_bytes(ct) != record["ciphertext_sha256"]:
            raise ValueError("chunk integrity failure")
        return cipher.decrypt(bytes.fromhex(record["nonce"]), ct,
                              f"{object_id}:{index}".encode())

    def read(self, object_id: str, start: int = 0, end: int | None = None) -> tuple[bytes, dict]:
        meta = self.meta(object_id)
        if meta is None:
            raise KeyError(object_id)
        cipher, detail = self._read_context(meta)
        end = meta["size"] - 1 if end is None else min(end, meta["size"] - 1)
        if start > end:
            return b"", meta
        out = bytearray()
        for index in range(start // CHUNK_SIZE, end // CHUNK_SIZE + 1):
            plain = self._read_chunk(object_id, index, cipher, detail)
            lo = max(0, start - index * CHUNK_SIZE)
            hi = min(len(plain), end - index * CHUNK_SIZE + 1)
            out.extend(plain[lo:hi])
        return bytes(out), meta

    def used(self, tenant: str) -> int:
        total = 0
        for meta_path in (self.root / "objects").glob("*/meta.json"):
            try:
                meta = json.loads(meta_path.read_text())
            except ValueError:
                continue
            if meta.get("tenant") == tenant:
                total += meta.get("size", 0)
        return total

    def delete(self, object_id: str) -> bool:
        with self.lock:
            directory = self.object_dir(object_id)
            if not directory.is_dir():
                return False
            shutil.rmtree(directory)
            return True

    def replicate(self, object_id: str) -> list[str]:
        with self.lock:
            meta = self.meta(object_id)
            if meta is None:
                return []
            if meta.get("replicated_to") == self.peers:
                return list(self.peers)
            original = json.dumps(meta, sort_keys=True)
            peers = list(self.peers)
        ok = []
        for peer in peers:
            try:
                self._send_to_peer(peer, object_id, meta)
                ok.append(peer)
            except Exception as exc:
                meta.setdefault("replication_errors", {})[peer] = str(exc)[:300]
        meta["replicated_to"] = ok
        # Network I/O cannot hold the local store lock: peers may be
        # replicating to each other. Revalidate before committing metadata.
        with self.lock:
            current = self.meta(object_id)
            if current is None or json.dumps(current, sort_keys=True) != original:
                return []
            atomic_write(self.object_dir(object_id) / "meta.json",
                         json.dumps(meta, indent=2, sort_keys=True).encode())
        return ok

    def _send_to_peer(self, peer: str, object_id: str, meta: dict) -> None:
        dek = unwrap_key(self.node_private, meta["key_wraps"][self.node_id])
        peer_meta = dict(meta)
        peer_id = self.peer_nodes.get(peer, peer)
        peer_meta["key_wraps"] = {
            self.node_id: meta["key_wraps"][self.node_id],
            peer_id: wrap_key(self.ensure_peer_key(peer), dek),
        }

        def put(path: str, data: bytes) -> None:
            req = urllib.request.Request(
                f"{peer}{path}", data=data, method="PUT",
                headers={"Authorization": f"Bearer {os.environ['AIFT_PEER_TOKEN']}",
                         "Content-Type": "application/octet-stream"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status != 200:
                    raise ValueError(f"status {resp.status}")

        put(f"/v1/internal/objects/{object_id}/meta.json",
            json.dumps(peer_meta, indent=2, sort_keys=True).encode())
        for record in meta["chunks_detail"]:
            chunk = (self.object_dir(object_id) / "chunks" / f"{record['index']:06d}.bin").read_bytes()
            if sha256_bytes(chunk) != record["ciphertext_sha256"]:
                raise ValueError("local chunk changed during replication")
            put(f"/v1/internal/objects/{object_id}/chunks/{record['index']:06d}.bin", chunk)

    def repair(self) -> dict:
        report = {"checked": 0, "repaired": 0, "failed": []}
        for meta_path in (self.root / "objects").glob("*/meta.json"):
            report["checked"] += 1
            object_id = meta_path.parent.name
            meta = json.loads(meta_path.read_text())
            desired = [p for p in self.peers]
            have = [p for p in meta.get("replicated_to", []) if p in desired]
            if len(have) < len(desired):
                if self.replicate(object_id):
                    report["repaired"] += 1
                else:
                    report["failed"].append(object_id)
            else:
                report["repaired"] += 1
        return report


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: Store
    server_version = "aift-objects"
    sys_version = ""

    def log_message(self, *args) -> None:
        return

    def _json(self, status: int, payload, head: bool = False) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(0 if head else len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message, "status": status})

    def _auth(self) -> dict | None:
        return self.store.authenticate(self.headers.get("Authorization"))

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self._error(413, "object too large")
            return b""
        return self.rfile.read(length) if length else b""

    def _tenant_quota(self, spec: dict) -> int:
        return int(spec.get("quota") or self.store.quota_bytes)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head=True)

    def _handle(self, head: bool) -> None:
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/healthz":
            self._json(200, {"status": "ok", "node": self.store.node_id,
                            "peers": self.store.peers}, head=head)
            return
        if path == "/v1/internal/peer-key":
            if not hmac.compare_digest(self.headers.get("Authorization", ""),
                                       f"Bearer {os.environ.get('AIFT_PEER_TOKEN', '')}"):
                self._error(401, "peer authentication required")
                return
            self._json(200, {"node": self.store.node_id,
                             "public_key": self.store.node_public}, head=head)
            return
        if path == "/v1/quota":
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            used = self.store.used(spec["tenant"])
            limit = self._tenant_quota(spec)
            self._json(200, {"tenant": spec["tenant"], "used_bytes": used,
                            "quota_bytes": limit, "available_bytes": max(0, limit - used)})
            return
        if path == "/v1/objects":
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            prefix = query.get("prefix", [""])[0]
            limit = min(200, int(query.get("limit", ["100"])[0]))
            objects = []
            for meta_path in (self.store.root / "objects").glob("*/meta.json"):
                try:
                    meta = json.loads(meta_path.read_text())
                except ValueError:
                    continue
                if meta.get("tenant") != spec["tenant"]:
                    continue
                if prefix and not meta["object_id"].startswith(prefix):
                    continue
                objects.append({"object_id": meta["object_id"], "size": meta["size"],
                                "sha256": meta["sha256"], "created": meta.get("created"),
                                "expires_at": meta.get("expires_at"),
                                "pinned": meta.get("pinned", False)})
            objects.sort(key=lambda item: item["created"] or "")
            self._json(200, {"objects": objects[-limit:], "count": len(objects)})
            return
        if path.startswith(("/v1/objects/", "/v1/tenant-objects/")):
            scoped = path.startswith("/v1/tenant-objects/")
            prefix = "/v1/tenant-objects/" if scoped else "/v1/objects/"
            rest = path[len(prefix):]
            object_id, _, sub = rest.partition("/")
            if not SHA256_RE.match(object_id):
                self._error(400, "invalid object id")
                return
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            if scoped:
                digest = object_id
                object_id = tenant_object_id(spec["tenant"], digest)
            meta = self.store.meta(object_id)
            if meta is None or (scoped and (meta.get("tenant") != spec["tenant"] or meta.get("sha256") != digest)):
                self._error(404, "object not found")
                return
            if meta.get("tenant") != spec["tenant"] and not spec.get("admin"):
                self._error(403, "not authorized for this object")
                return
            if meta.get("expires_at") and meta["expires_at"] < now():
                self.store.delete(object_id)
                self._error(410, "object expired")
                return
            if sub == "metadata":
                self._json(200, {k: v for k, v in meta.items() if k != "chunks_detail"}, head=head)
                return
            if sub == "challenge":
                self._json(200, {"object_id": object_id, "sha256": meta["sha256"],
                                "size": meta["size"],
                                "chunks": meta["chunks_detail"]}, head=head)
                return
            if sub:
                self._error(404, "not found")
                return
            rng = self.headers.get("Range")
            start, end, status = 0, meta["size"] - 1, 200
            if rng and rng.startswith("bytes="):
                first, _, last = rng[6:].split(",")[0].partition("-")
                try:
                    if first == "":
                        start = max(0, meta["size"] - int(last))
                    else:
                        start = int(first)
                        end = int(last) if last else meta["size"] - 1
                except ValueError:
                    self._error(416, "unsatisfiable range")
                    return
                end = min(end, meta["size"] - 1)
                if start < 0 or start > end or start >= meta["size"]:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{meta['size']}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            data, meta = self.store.read(object_id, start, end)
            self.send_response(status)
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{meta['size']}")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", f'"{meta["sha256"][:32]}"')
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Object-SHA256", meta["sha256"])
            self.send_header("X-Object-Encryption", meta["cipher"])
            if scoped:
                self.send_header("X-Object-Identity", "tenant-v1")
            self.end_headers()
            if not head:
                self.wfile.write(data)
            return
        self._error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path in ("/v1/objects", "/v1/tenant-objects"):
            scoped = path == "/v1/tenant-objects"
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            if not spec.get("write"):
                self._error(403, "write not authorized")
                return
            body = self._body()
            if not body:
                self._error(400, "empty object")
                return
            digest = sha256_bytes(body)
            object_id = tenant_object_id(spec["tenant"], digest) if scoped else digest
            try:
                with self.store.lock:
                    existing = self.store.meta(object_id)
                    if existing is not None and (existing.get("tenant") != spec["tenant"]
                                                 or existing.get("sha256") != digest):
                        self._error(409, "object identity conflict")
                        return
                    if existing is None and len(body) > self._tenant_quota(spec) - self.store.used(spec["tenant"]):
                        self._error(507, "quota exceeded")
                        return
                    meta = self.store.put(object_id, spec["tenant"], body,
                                         pinned=bool(query.get("pinned")),
                                         expiry=query.get("expires_at", [None])[0])
            except ValueError:
                self._error(409, "object identity conflict")
                return
            self.store.replicate(object_id)
            response = {"object_id": object_id, "sha256": meta["sha256"],
                        "size": meta["size"], "pinned": meta["pinned"]}
            if scoped:
                response["identity"] = "tenant-v1"
            self._json(201, response)
            return
        if path == "/v1/admin/repair":
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            if not spec.get("admin"):
                self._error(403, "admin required")
                return
            self._json(200, self.store.repair())
            return
        if path == "/v1/admin/nodes":
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            if not spec.get("admin"):
                self._error(403, "admin required")
                return
            body = self._body()
            try:
                payload = json.loads(body or b"{}")
                peers = [str(p) for p in payload.get("peers", [])]
            except ValueError:
                self._error(400, "invalid json")
                return
            self.store.peers = [p for p in peers if p and p != self.store.node_id]
            atomic_write(self.store.root / "peers.json",
                         json.dumps({"peers": self.store.peers}).encode())
            self._json(200, {"node": self.store.node_id, "peers": self.store.peers})
            return
        if path == "/v1/uploads":
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            if not spec.get("write"):
                self._error(403, "write not authorized")
                return
            body = self._body()
            try:
                payload = json.loads(body or b"{}")
            except ValueError:
                self._error(400, "invalid json")
                return
            size = int(payload.get("size", 0))
            if size <= 0 or size > MAX_OBJECT:
                self._error(413, "invalid size")
                return
            if size > self._tenant_quota(spec) - self.store.used(spec["tenant"]):
                self._error(507, "quota exceeded")
                return
            upload_id = sha256_bytes(os.urandom(16))
            upload_key = os.urandom(32)
            record = {"tenant": spec["tenant"], "size": size,
                      "expected_sha256": payload.get("sha256"), "created": now(),
                      "key_wrapped": wrap_key(self.store.node_public, upload_key), "chunks": {}}
            self.store.uploads[upload_id] = record
            atomic_write(self.store.root / "uploads" / f"{upload_id}.json",
                         json.dumps(record).encode())
            (self.store.root / "uploads" / upload_id).mkdir(exist_ok=True)
            self._json(201, {"upload_id": upload_id, "chunk_size": CHUNK_SIZE, "size": size})
            return
        if path.startswith("/v1/uploads/"):
            upload_id = path.split("/")[3]
            upload = self.store.uploads.get(upload_id)
            if upload is None:
                file_path = self.store.root / "uploads" / f"{upload_id}.json"
                if file_path.is_file():
                    upload = json.loads(file_path.read_text())
                    self.store.uploads[upload_id] = upload
            if upload is None:
                self._error(404, "upload not found")
                return
            spec = self._auth()
            if not spec or upload["tenant"] != spec["tenant"]:
                self._error(403, "not authorized")
                return
            if path.endswith("/complete"):
                body = self._body()
                try:
                    payload = json.loads(body or b"{}")
                except ValueError:
                    self._error(400, "invalid json")
                    return
                chunks = upload["chunks"]
                expected_count = (upload["size"] + CHUNK_SIZE - 1) // CHUNK_SIZE
                if len(chunks) != expected_count:
                    self._error(409, "incomplete upload")
                    return
                upload_key = unwrap_key(self.store.node_private, upload["key_wrapped"])
                parts = []
                for index in range(expected_count):
                    record = chunks.get(str(index))
                    if record is None:
                        self._error(409, "incomplete upload")
                        return
                    ct = (self.store.root / "uploads" / upload_id / f"{index:06d}.bin").read_bytes()
                    if sha256_bytes(ct) != record["ciphertext_sha256"]:
                        self._error(409, "chunk integrity failure")
                        return
                    parts.append(AESGCM(upload_key).decrypt(
                        bytes.fromhex(record["nonce"]), ct, f"upload:{upload_id}:{index}".encode()))
                assembled = b"".join(parts)
                digest = sha256_bytes(assembled)
                expected = payload.get("sha256") or upload.get("expected_sha256")
                if expected and digest != expected:
                    self._error(422, "checksum mismatch")
                    return
                object_id = digest
                try:
                    with self.store.lock:
                        existing = self.store.meta(object_id)
                        if existing is not None and (existing.get("tenant") != upload["tenant"]
                                                     or existing.get("sha256") != digest):
                            self._error(409, "object identity conflict")
                            return
                        if existing is None and len(assembled) > self._tenant_quota(spec) - self.store.used(spec["tenant"]):
                            self._error(507, "quota exceeded")
                            return
                        self.store.put(object_id, upload["tenant"], assembled)
                except ValueError:
                    self._error(409, "object identity conflict")
                    return
                self.store.replicate(object_id)
                self._json(201, {"object_id": object_id, "sha256": digest,
                                "size": len(assembled)})
                return
            if path.endswith("/abort"):
                self.store.uploads.pop(upload_id, None)
                (self.store.root / "uploads" / f"{upload_id}.json").unlink(missing_ok=True)
                shutil.rmtree(self.store.root / "uploads" / upload_id, ignore_errors=True)
                self._json(200, {"aborted": True})
                return
            self._error(404, "not found")
            return
        self._error(404, "not found")

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path.startswith("/v1/uploads/") and "/chunks/" in path:
            try:
                upload_id = path.split("/")[3]
                index = int(path.split("/chunks/")[1].split("/")[0])
            except (IndexError, ValueError):
                self._error(400, "invalid upload path")
                return
            upload = self.store.uploads.get(upload_id)
            if upload is None:
                file_path = self.store.root / "uploads" / f"{upload_id}.json"
                if file_path.is_file():
                    upload = json.loads(file_path.read_text())
                    self.store.uploads[upload_id] = upload
            if upload is None:
                self._error(404, "upload not found")
                return
            spec = self._auth()
            if not spec or upload["tenant"] != spec["tenant"]:
                self._error(403, "not authorized")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > CHUNK_SIZE:
                self._error(413, "invalid chunk size")
                return
            data = self.rfile.read(length)
            upload_key = unwrap_key(self.store.node_private, upload["key_wrapped"])
            nonce = os.urandom(12)
            ct = AESGCM(upload_key).encrypt(nonce, data, f"upload:{upload_id}:{index}".encode())
            atomic_write(self.store.root / "uploads" / upload_id / f"{index:06d}.bin", ct)
            upload["chunks"][str(index)] = {"nonce": nonce.hex(),
                                           "ciphertext_sha256": sha256_bytes(ct),
                                           "size": length}
            atomic_write(self.store.root / "uploads" / f"{upload_id}.json",
                         json.dumps(upload).encode())
            self._json(201, {"index": index, "received": length})
            return
        if path.startswith("/v1/internal/objects/"):
            parts = path.split("/")
            if len(parts) < 6:
                self._error(400, "invalid replication path")
                return
            object_id, rel = parts[4], "/".join(parts[5:])
            if not hmac.compare_digest(self.headers.get("Authorization", ""),
                                       f"Bearer {os.environ.get('AIFT_PEER_TOKEN', '')}"):
                self._error(401, "peer authentication required")
                return
            if not SHA256_RE.fullmatch(object_id):
                self._error(400, "invalid replication object id")
                return
            directory = self.store.object_dir(object_id)
            if rel == "meta.json":
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    meta = json.loads(data)
                except ValueError:
                    self._error(400, "invalid meta")
                    return
                try:
                    digest = meta["sha256"]
                    tenant = meta["tenant"]
                    if (not SHA256_RE.fullmatch(digest) or meta["object_id"] != object_id
                            or object_id not in (digest, tenant_object_id(tenant, digest))):
                        raise ValueError("identity")
                except (ValueError, TypeError, KeyError):
                    self._error(400, "invalid replication identity")
                    return
                with self.store.lock:
                    existing = self.store.meta(object_id)
                    if existing is not None and (existing.get("tenant") != tenant
                                                 or existing.get("sha256") != digest):
                        self._error(409, "object identity conflict")
                        return
                    for record in meta.get("chunks_detail", []):
                        path = directory / "chunks" / f"{record['index']:06d}.bin"
                        if path.is_file() and sha256_bytes(path.read_bytes()) != record["ciphertext_sha256"]:
                            self._error(409, "chunk mismatch")
                            return
                    directory.mkdir(parents=True, exist_ok=True)
                    atomic_write(directory / "meta.json", data)
                self._json(200, {"ok": True})
                return
            match = re.fullmatch(r"chunks/(\d{6})\.bin", rel)
            if not match:
                self._error(400, "invalid replication path")
                return
            meta = self.store.meta(object_id)
            if meta is None:
                self._error(409, "metadata not received first")
                return
            index = int(match.group(1))
            record = next((c for c in meta["chunks_detail"] if c["index"] == index), None)
            if record is None:
                self._error(400, "unknown chunk")
                return
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if sha256_bytes(data) != record["ciphertext_sha256"]:
                self._error(422, "chunk digest mismatch")
                return
            atomic_write(directory / "chunks" / f"{index:06d}.bin", data)
            if self.store.kubo is not None:
                cid = self.store.kubo.add_bytes(data)
                self.store.kubo.pin_add(cid)
                record["cid"] = cid
                atomic_write(directory / "meta.json",
                             json.dumps(meta, indent=2, sort_keys=True).encode())
            self._json(200, {"ok": True})
            return
        self._error(404, "not found")

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path.startswith("/v1/objects/"):
            object_id = path.split("/")[3]
            if not SHA256_RE.match(object_id):
                self._error(400, "invalid object id")
                return
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            meta = self.store.meta(object_id)
            if meta is None:
                self._error(404, "object not found")
                return
            if meta.get("tenant") != spec["tenant"] and not spec.get("admin"):
                self._error(403, "not authorized")
                return
            if parse_qs(urlsplit(self.path).query).get("pinned") and meta.get("pinned"):
                self._error(403, "pinned object requires unpin first")
                return
            self.store.delete(object_id)
            self._json(200, {"deleted": object_id})
            return
        if path.startswith("/v1/objects/") and path.endswith("/pin"):
            object_id = path.split("/")[3]
            spec = self._auth()
            if not spec:
                self._error(401, "authentication required")
                return
            meta = self.store.meta(object_id)
            if meta is None:
                self._error(404, "object not found")
                return
            if meta.get("tenant") != spec["tenant"] and not spec.get("admin"):
                self._error(403, "not authorized")
                return
            meta["pinned"] = True
            atomic_write(self.store.object_dir(object_id) / "meta.json",
                         json.dumps(meta, indent=2, sort_keys=True).encode())
            self._json(200, {"object_id": object_id, "pinned": True})
            return
        self._error(404, "not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Federation object storage")
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--node-id", required=True)
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--peers", default="")
    p.add_argument("--quota-bytes", type=int, default=10 * 1024 * 1024 * 1024)
    p.add_argument("--tenants", required=True, type=Path)
    p.add_argument("--node-key-file", required=True, type=Path)
    p.add_argument("--kubo-api", default=None)
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        raw = json.loads(args.tenants.read_text())
        mode = args.tenants.stat().st_mode
        if mode & 0o077:
            sys.stderr.write(json.dumps({"event": "unsafe_perms", "mode": oct(mode)}) + "\n")
            return 2
        tokens = {hashlib.sha256(token.encode()).hexdigest(): spec for token, spec in raw.items()}
        store = Store(args.root, args.node_id, [p for p in args.peers.split(",") if p],
                      args.quota_bytes, tokens, args.node_key_file, args.kubo_api)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(json.dumps({"event": "startup_failed", "error": str(exc)}) + "\n")
        return 2
    Handler.store = store
    httpd = Server((args.bind, args.port), Handler)
    sys.stdout.write(json.dumps({"event": "ready", "node": args.node_id, "port": args.port}) + "\n")
    sys.stdout.flush()
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())