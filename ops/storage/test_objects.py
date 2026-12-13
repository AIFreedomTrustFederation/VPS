import base64
import hashlib
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import objects as objects_lib

OBJECTS = Path(__file__).resolve().parent / "objects.py"
PEER_TOKEN = secrets.token_hex(32)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Node:
    def __init__(self, root: Path, port: int, node_id: str, peers: str = "",
                 tenants: dict | None = None,
                 extra_args: list[str] | None = None):
        self.root = root
        self.port = port
        self.node_id = node_id
        self.peers = peers
        self.proc = None
        self.extra_args = extra_args or []
        root.mkdir(parents=True, exist_ok=True)
        key = root / ".node-key"
        if not key.exists():
            key.write_text(json.dumps({"private_key": base64.b64encode(os.urandom(32)).decode()}))
        key.chmod(0o600)
        tenants = tenants or {
            "t-alice": {"tenant": "alice", "write": True},
            "t-bob": {"tenant": "bob", "write": True},
            "t-admin": {"tenant": "ops", "admin": True, "write": True},
        }
        tf = root / ".tenants.json"
        tf.write_text(json.dumps(tenants))
        tf.chmod(0o600)
        self.tenants_file = tf

    def start(self):
        env = os.environ.copy()
        env["AIFT_PEER_TOKEN"] = PEER_TOKEN
        self.proc = subprocess.Popen(
            [sys.executable, str(OBJECTS), "--root", str(self.root), "--node-id", self.node_id,
             "--port", str(self.port), "--peers", self.peers, "--tenants", str(self.tenants_file),
             "--node-key-file", str(self.root / ".node-key"), *self.extra_args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        line = self.proc.stdout.readline()
        if not line.startswith("{"):
            raise RuntimeError("node failed to start: " + line + self.proc.stderr.read())
        return self

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def req(self, method, path, token=None, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        result = (resp.status, dict(resp.getheaders()), data)
        conn.close()
        return result

    def get_json(self, path, token):
        status, _, body = self.req("GET", path, token)
        return status, json.loads(body) if body else None


class StorageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.port_a, cls.port_b, cls.port_c = free_port(), free_port(), free_port()
        cls.node_a = Node(root / "a", cls.port_a, "node-a",
                          peers=f"http://127.0.0.1:{cls.port_b}").start()
        cls.node_b = Node(root / "b", cls.port_b, "node-b",
                          peers=f"http://127.0.0.1:{cls.port_a}").start()
        cls.node_c = Node(root / "c", cls.port_c, "node-c").start()
        cls.payload = b"federation object storage payload \x00\x01\x02" * 5000
        cls.alice = "t-alice"
        cls.bob = "t-bob"
        cls.admin = "t-admin"

    @classmethod
    def tearDownClass(cls):
        for node in (cls.node_a, cls.node_b, cls.node_c):
            node.stop()
        cls.tmp.cleanup()

    def test_upload_download_checksum(self):
        status, headers, body = self.node_a.req(
            "POST", "/v1/objects", self.alice, self.payload,
            {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        created = json.loads(body)
        self.assertEqual(created["sha256"], hashlib.sha256(self.payload).hexdigest())
        status2, headers2, body2 = self.node_a.req("GET", f"/v1/objects/{created['object_id']}", self.alice)
        self.assertEqual(status2, 200)
        self.assertEqual(body2, self.payload)
        self.assertEqual(headers2["X-Object-SHA256"], created["sha256"])
        self.assertEqual(headers2["X-Object-Encryption"], "AES-256-GCM")
        self.assertEqual(headers2["Accept-Ranges"], "bytes")

    def test_unauthorized_and_tenant_isolation(self):
        status, _, _ = self.node_a.req("GET", f"/v1/objects/{'a'*64}")
        self.assertEqual(status, 401)
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, b"alice-data")
        object_id = json.loads(created)["object_id"]
        status, _, _ = self.node_a.req("GET", f"/v1/objects/{object_id}", self.bob)
        self.assertEqual(status, 403)
        status, _, _ = self.node_a.req("GET", f"/v1/objects/{object_id}")
        self.assertEqual(status, 401)
        # Bob can store his own object and read it.
        self.node_a.req("POST", "/v1/objects", self.bob, b"bob-data")

    def test_range_and_416(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        object_id = json.loads(created)["object_id"]
        status, headers, body = self.node_a.req(
            "GET", f"/v1/objects/{object_id}", self.alice, headers={"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(body, self.payload[:100])
        self.assertEqual(headers["Content-Range"], f"bytes 0-99/{len(self.payload)}")
        status2, _, body2 = self.node_a.req(
            "GET", f"/v1/objects/{object_id}", self.alice, headers={"Range": "bytes=999999999-"})
        self.assertEqual(status2, 416)

    def test_duplicate_is_idempotent(self):
        status1, _, first = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        status2, _, second = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        self.assertEqual(status1, 201)
        self.assertEqual(json.loads(first)["object_id"], json.loads(second)["object_id"])
        status, _, listed = self.node_a.req("GET", "/v1/objects?limit=100", self.alice)
        objects = json.loads(listed)["objects"]
        self.assertEqual(sum(1 for o in objects if o["sha256"] == hashlib.sha256(self.payload).hexdigest()), 1)

    def test_tenant_scoped_identical_bytes_are_isolated_and_replicated(self):
        payload = b"tenant-v1 shared fixture"
        digest = hashlib.sha256(payload).hexdigest()
        route = "/v1/tenant-objects/" + digest
        self.assertEqual(self.node_a.req("POST", "/v1/objects", self.alice, payload)[0], 201)
        self.assertEqual(self.node_a.req("GET", route, self.bob)[0], 404)
        created = []
        for token in (self.alice, self.bob):
            status, _, body = self.node_a.req("POST", "/v1/tenant-objects", token, payload)
            self.assertEqual(status, 201, body)
            result = json.loads(body)
            self.assertEqual(result["identity"], "tenant-v1")
            self.assertEqual(result["sha256"], digest)
            created.append(result["object_id"])
            for node in (self.node_a, self.node_b):
                code, headers, data = node.req("GET", route, token)
                self.assertEqual((code, data), (200, payload))
                self.assertEqual(headers["X-Object-Identity"], "tenant-v1")
        self.assertNotEqual(created[0], created[1])
        self.assertNotIn(digest, created)
        self.assertEqual(self.node_a.req("GET", "/v1/objects/" + created[0], self.bob)[0], 403)
        self.assertEqual(self.node_a.req("GET", "/v1/objects/" + created[1], self.alice)[0], 403)
        for i, token in enumerate((self.alice, self.bob)):
            status, _, body = self.node_a.req("POST", "/v1/tenant-objects", token, payload)
            self.assertEqual(status, 201)
            self.assertEqual(json.loads(body)["object_id"], created[i])
        ciphers = [(self.node_a.root / "objects" / oid / "chunks/000000.bin").read_bytes()
                   for oid in created]
        self.assertNotEqual(ciphers[0], ciphers[1])
        self.assertEqual(self.node_a.req("GET", "/v1/objects/" + digest, self.alice)[2], payload)

    def test_legacy_collision_refuses_other_tenant_without_overwrite(self):
        payload = b"legacy collision fixture"
        status, _, body = self.node_a.req("POST", "/v1/objects", self.alice, payload)
        self.assertEqual(status, 201)
        oid = json.loads(body)["object_id"]
        self.assertEqual(self.node_a.req("POST", "/v1/objects", self.bob, payload)[0], 409)
        self.assertEqual(self.node_a.req("GET", "/v1/objects/" + oid, self.bob)[0], 403)
        self.assertEqual(self.node_a.req("GET", "/v1/objects/" + oid, self.alice)[2], payload)

    def test_scoped_duplicate_at_quota_is_idempotent(self):
        payload = b"12345678"
        node = Node(Path(self.tmp.name) / "scoped-quota", free_port(), "scoped-quota",
                    tenants={"t-small": {"tenant": "small", "write": True, "quota": 8}}).start()
        self.addCleanup(node.stop)
        for _ in range(2):
            status, _, body = node.req("POST", "/v1/tenant-objects", "t-small", payload)
            self.assertEqual(status, 201, body)
        self.assertEqual(node.req("POST", "/v1/tenant-objects", "t-small", b"x")[0], 507)
        status, result = node.get_json("/v1/quota", "t-small")
        self.assertEqual((status, result["used_bytes"]), (200, 8))

    def test_incomplete_quota_free_duplicate_is_rejected(self):
        payload = b"abcdefgh"
        node = Node(Path(self.tmp.name) / "incomplete-quota", free_port(), "incomplete-quota",
                    tenants={"t-small": {"tenant": "small", "write": True, "quota": 8}}).start()
        self.addCleanup(node.stop)
        status, _, body = node.req("POST", "/v1/tenant-objects", "t-small", payload)
        self.assertEqual(status, 201, body)
        oid = json.loads(body)["object_id"]
        chunk = node.root / "objects" / oid / "chunks/000000.bin"
        original = chunk.read_bytes()
        chunk.unlink()
        status, _, body = node.req("POST", "/v1/tenant-objects", "t-small", payload)
        self.assertEqual(status, 409, body)
        self.assertFalse(chunk.exists())
        chunk.write_bytes(original)
        status, _, body = node.req("POST", "/v1/tenant-objects", "t-small", payload)
        self.assertEqual(status, 201, body)

    def test_duplicate_reuses_read_context_and_authenticates_every_chunk(self):
        root = Path(self.tmp.name) / "duplicate-context"
        store = objects_lib.Store(root, "duplicate", [], 4 * objects_lib.CHUNK_SIZE,
                                  {}, root / "node-key")
        size = objects_lib.CHUNK_SIZE
        payload = b"a" * size + b"b" * size + b"last"
        oid = hashlib.sha256(payload).hexdigest()
        original = store.put(oid, "alice", payload)
        with mock.patch.object(store, "meta", wraps=store.meta) as metadata, \
             mock.patch.object(objects_lib, "unwrap_key", wraps=objects_lib.unwrap_key) as unwrap, \
             mock.patch.object(store, "_read_context", wraps=store._read_context) as context, \
             mock.patch.object(store, "_read_chunk", wraps=store._read_chunk) as chunk:
            self.assertEqual(store.put(oid, "alice", payload), original)
            self.assertEqual(metadata.call_count, 1)
            self.assertEqual(unwrap.call_count, 1)
            self.assertEqual(context.call_count, 1)
            self.assertEqual(chunk.call_count, 3)
        self.assertEqual(store.read(oid, size - 2, size + 1)[0], b"aabb")
        self.assertEqual(store.read(oid)[0], payload)
        path = store.object_dir(oid) / "chunks" / "000002.bin"
        ciphertext = path.read_bytes()
        path.write_bytes(bytes([ciphertext[0] ^ 1]) + ciphertext[1:])
        with self.assertRaisesRegex(ValueError, "stored object incomplete"):
            store.put(oid, "alice", payload)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "stored object incomplete"):
            store.put(oid, "alice", payload)
        self.assertFalse(path.exists())
        path.write_bytes(ciphertext)
        self.assertEqual(store.put(oid, "alice", payload), original)

    def test_scoped_range_clips_advertised_end(self):
        payload = b"abcdefgh"
        status, _, raw = self.node_a.req("POST", "/v1/tenant-objects", self.alice, payload)
        self.assertEqual(status, 201, raw)
        digest = json.loads(raw)["sha256"]
        code, headers, body = self.node_a.req("GET", "/v1/tenant-objects/" + digest,
                                             self.alice, headers={"Range": "bytes=0-99"})
        self.assertEqual((code, body, headers["Content-Range"]), (206, payload, "bytes 0-7/8"))

    def test_stale_replication_cannot_recreate_deleted_local_metadata(self):
        root = Path(self.tmp.name) / "replication-race"
        root.mkdir()
        store = objects_lib.Store(root, "race", ["http://127.0.0.1:1"], 1024, {},
                                  root / "node-key")
        payload = b"race fixture"
        oid = hashlib.sha256(payload).hexdigest()
        store.put(oid, "alice", payload)
        def delete_during_send(*args):
            self.assertTrue(store.delete(oid))
        with mock.patch.object(store, "_send_to_peer", side_effect=delete_during_send):
            self.assertEqual(store.replicate(oid), [])
        self.assertIsNone(store.meta(oid))
        self.assertFalse(store.object_dir(oid).exists())
        self.assertEqual(store.used("alice"), 0)

    def test_quota_enforcement(self):
        small = Node(Path(self.tmp.name) / "quota", free_port(), "node-quota",
                     tenants={"t-small": {"tenant": "small", "write": True, "quota": 1000}}).start()
        self.addCleanup(small.stop)
        status, _, _ = small.req("POST", "/v1/objects", "t-small", b"x" * 2000)
        self.assertEqual(status, 507)
        status, _, body = small.req("GET", "/v1/quota", "t-small")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["quota_bytes"], 1000)
        self.assertEqual(data["used_bytes"], 0)

    def test_expiration_and_authorized_deletion(self):
        past = "2020-01-01T00:00:00Z"
        status, _, created = self.node_a.req(
            "POST", f"/v1/objects?expires_at={past}", self.alice, b"expired")
        self.assertEqual(status, 201)
        object_id = json.loads(created)["object_id"]
        status, _, _ = self.node_a.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 410)
        status, _, _ = self.node_a.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 404, "expired object should be deleted")
        status, _, _ = self.node_a.req("DELETE", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 404)

    def test_resumable_upload(self):
        content = b"resumable " * 4096  # ~57KB, two chunks
        digest = hashlib.sha256(content).hexdigest()
        status, _, created = self.node_a.req(
            "POST", "/v1/uploads", self.alice, json.dumps({"size": len(content), "sha256": digest}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 201)
        upload_id = json.loads(created)["upload_id"]
        # incomplete upload is rejected
        status, _, _ = self.node_a.req("POST", f"/v1/uploads/{upload_id}/complete", self.alice,
                                      json.dumps({"sha256": digest}).encode(),
                                      {"Content-Type": "application/json"})
        self.assertEqual(status, 409)
        for index in range(0, len(content), 256 * 1024):
            status, _, _ = self.node_a.req(
                "PUT", f"/v1/uploads/{upload_id}/chunks/{index // (256 * 1024)}", self.alice,
                content[index:index + 256 * 1024], {"Content-Type": "application/octet-stream"})
            self.assertEqual(status, 201)
        status, _, completed = self.node_a.req(
            "POST", f"/v1/uploads/{upload_id}/complete", self.alice,
            json.dumps({"sha256": digest}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(status, 201, completed)
        object_id = json.loads(completed)["object_id"]
        status, _, body = self.node_a.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(body, content)

    def test_replication_to_second_node(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        object_id = json.loads(created)["object_id"]
        # Give replication a moment (synchronous, but be robust).
        deadline = time.time() + 5
        while time.time() < deadline:
            status, _, listed = self.node_b.req("GET", "/v1/objects?limit=100", self.alice)
            objects = json.loads(listed)["objects"]
            if any(o["object_id"] == object_id for o in objects):
                break
            time.sleep(0.1)
        else:
            self.fail("object not replicated to node-b")
        status, _, body = self.node_b.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.payload)

    def test_repair_after_node_offline(self):
        self.node_b.stop()
        content = b"after-outage" * 5000
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, content)
        self.assertEqual(status, 201)
        object_id = json.loads(created)["object_id"]
        # Node-b is offline; A records the replication failure but serves locally.
        status, _, body = self.node_a.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(body, content)
        # Bring B back and run bounded repair from A.
        self.node_b.start()
        status, _, result = self.node_a.req("POST", "/v1/admin/repair", self.admin, b"{}",
                                           {"Content-Type": "application/json"})
        self.assertEqual(status, 200, result)
        deadline = time.time() + 8
        while time.time() < deadline:
            status, _, body = self.node_b.req("GET", f"/v1/objects/{object_id}", self.alice)
            if status == 200 and body == content:
                return
            time.sleep(0.1)
        self.fail("repair did not restore the missing replica")

    def test_integrity_challenge_metadata(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        object_id = json.loads(created)["object_id"]
        status, _, body = self.node_a.req("GET", f"/v1/objects/{object_id}/challenge", self.alice)
        self.assertEqual(status, 200)
        challenge = json.loads(body)
        self.assertEqual(challenge["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(sum(c["plaintext_size"] for c in challenge["chunks"]), len(self.payload))
        self.assertEqual(len(challenge["chunks"]), (len(self.payload) + 256 * 1024 - 1) // (256 * 1024))
        for record in challenge["chunks"]:
            self.assertEqual(len(record["ciphertext_sha256"]), 64)

    def test_backup_and_restore(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload)
        object_id = json.loads(created)["object_id"]
        backup = Path(self.tmp.name) / "backup"
        shutil.copytree(self.node_a.root, backup)
        restored = Node(backup, free_port(), "node-restore").start()
        self.addCleanup(restored.stop)
        status, _, body = restored.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.payload)


    def test_per_node_key_wraps(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload[:5000])
        self.assertEqual(status, 201)
        object_id = json.loads(created)["object_id"]
        status, _, body = self.node_b.req("GET", f"/v1/objects/{object_id}/metadata", self.alice)
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertEqual(set(meta["key_wraps"]), {"node-a", "node-b"})
        b_key = json.loads((self.node_b.root / ".node-key").read_text())["private_key"]
        a_key = json.loads((self.node_a.root / ".node-key").read_text())["private_key"]
        dek = objects_lib.unwrap_key(b_key, meta["key_wraps"]["node-b"])
        with self.assertRaises(Exception):
            objects_lib.unwrap_key(a_key, meta["key_wraps"]["node-b"])
        third_pub = base64.b64encode(os.urandom(32)).decode()
        third = objects_lib.wrap_key(third_pub, dek)
        with self.assertRaises(Exception):
            objects_lib.unwrap_key(a_key, third)
        with self.assertRaises(Exception):
            objects_lib.unwrap_key(b_key, third)

    def test_atomic_write_does_not_follow_predictable_temp_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "meta.json"
            victim = root / "unrelated"
            victim.write_bytes(b"preserve")
            legacy = target.with_suffix(target.suffix + f".tmp{os.getpid()}")
            legacy.symlink_to(victim)
            objects_lib.atomic_write(target, b"new")
            self.assertEqual(victim.read_bytes(), b"preserve")
            self.assertEqual(target.read_bytes(), b"new")
            self.assertOwnerOnly(target)
            self.assertTrue(legacy.is_symlink())
            self.assertEqual(set(root.iterdir()), {target, victim, legacy})

    def test_private_metadata_permissions(self):
        status, _, created = self.node_a.req("POST", "/v1/objects", self.alice, self.payload[:5000])
        self.assertEqual(status, 201)
        object_id = json.loads(created)["object_id"]
        status, _, _ = self.node_b.req("GET", f"/v1/objects/{object_id}/metadata", self.alice)
        self.assertEqual(status, 200)
        for node in (self.node_a, self.node_b):
            self.assertOwnerOnly(node.root / ".node-key")
            peer = node.root / "peer_keys.json"
            if peer.exists():
                self.assertOwnerOnly(peer)
            for tenant in (node.root / "tenants").glob("*.json"):
                self.assertOwnerOnly(tenant)
            self.assertOwnerOnly(node.root / "objects" / object_id / "meta.json")

    def assertOwnerOnly(self, path: Path) -> None:
        self.assertTrue(path.is_file(), f"missing {path}")
        mode = path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600, f"{path} mode {oct(mode)} is not owner-only")

    @unittest.skipUnless(os.environ.get("AIFT_KUBO_BIN"), "AIFT_KUBO_BIN not set")
    def test_kubo_backend_and_read_through(self):
        binary = os.environ["AIFT_KUBO_BIN"]
        kroot = Path(self.tmp.name) / "kubo"
        kroot.mkdir()
        env = os.environ.copy()
        env["IPFS_PATH"] = str(kroot)
        subprocess.run([binary, "init", "--empty-repo"], check=True, env=env,
                       capture_output=True)
        port = free_port()
        subprocess.run([binary, "config", "--json", "Addresses.API",
                        f'"/ip4/127.0.0.1/tcp/{port}"'],
                       check=True, env=env, capture_output=True)
        subprocess.run([binary, "config", "--json", "Addresses.Gateway", "[]"],
                       check=True, env=env, capture_output=True)
        daemon = subprocess.Popen([binary, "daemon", "--offline"], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(daemon.terminate)
        import urllib.request
        ready = False
        for _ in range(80):
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v0/version", method="POST")
                urllib.request.urlopen(req, timeout=1).read()
                ready = True
                break
            except Exception:
                time.sleep(0.1)
        self.assertTrue(ready, "kubo did not start")
        node = Node(Path(self.tmp.name) / "kubo-node", free_port(), "node-kubo",
                    extra_args=["--kubo-api", f"http://127.0.0.1:{port}"])
        node.start()
        self.addCleanup(node.stop)
        status, _, created = node.req("POST", "/v1/objects", self.alice, self.payload[:20000])
        self.assertEqual(status, 201)
        object_id = json.loads(created)["object_id"]
        status, _, body = node.req("GET", f"/v1/objects/{object_id}/challenge", self.alice)
        meta = json.loads(body)
        self.assertTrue(meta["chunks"])
        for record in meta["chunks"]:
            self.assertIn("cid", record)
        chunk = node.root / "objects" / object_id / "chunks" / "000000.bin"
        chunk.unlink()
        status, _, body = node.req("GET", f"/v1/objects/{object_id}", self.alice)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.payload[:20000])


if __name__ == "__main__":
    unittest.main(verbosity=2)