import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import serve

HERE = Path(__file__).resolve().parent
SERVE = HERE / "serve.py"
COMMIT = "a" * 40


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Fixture:
    def __init__(self, root: Path):
        self.root = root
        (root / "assets").mkdir(parents=True)
        (root / "images").mkdir()
        (root / "index.html").write_text(
            '<!doctype html><html lang="en"><body><div id="root">fixture</div>'
            '<script type="module" src="/assets/index-ABCDEF123.js"></script>'
            '<link rel="stylesheet" href="/assets/index-ABCDEF123.css"></body></html>'
        )
        (root / "assets/index-ABCDEF123.js").write_text("console.log('fixture');\n")
        (root / "assets/index-ABCDEF123.css").write_text("body{color:#000}\n")
        (root / "data.json").write_text(json.dumps({"ok": True}))
        (root / "site.webmanifest").write_text('{"name":"fixture","short_name":"f"}')
        (root / "placeholder.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        (root / "images/pic.png").write_bytes(bytes(range(256)) * 4)
        (root / "release-marker.json").write_text(
            json.dumps({"commit": COMMIT, "repository": "AIFreedomTrustFederation/c-848263"})
        )


class OriginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls._cleanup = cls.tmp.cleanup
        cls.root = Path(cls.tmp.name) / "release"
        cls.root.mkdir()
        Fixture(cls.root)
        cls.digest = serve.root_digest(cls.root)
        cls.port = free_port()
        cls.proc = subprocess.Popen(
            [sys.executable, str(SERVE), "--root", str(cls.root), "--port", str(cls.port),
             "--bind", "127.0.0.1", "--expected-commit", COMMIT,
             "--expected-digest", cls.digest, "--app", "fixture"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        line = cls.proc.stdout.readline()
        if not line.startswith("{"):
            raise RuntimeError("origin did not start: " + line + cls.proc.stderr.read())
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()
        cls.proc.send_signal(subprocess.signal.SIGTERM)
        cls.proc.wait(timeout=10)

    def request(self, path, method="GET", headers=None):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        result = (resp.status, dict(resp.getheaders()), body)
        conn.close()
        return result

    def test_index_and_headers(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("id=\"root\"", body.decode())
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertNotIn("Strict-Transport-Security", headers)

    def test_marker(self):
        status, headers, body = self.request("/release-marker.json")
        self.assertEqual(status, 200)
        marker = json.loads(body)
        self.assertEqual(marker["commit"], COMMIT)
        self.assertEqual(marker["repository"], "AIFreedomTrustFederation/c-848263")
        self.assertIn("no-cache", headers["Cache-Control"])

    def test_hashed_asset_cache(self):
        status, headers, body = self.request("/assets/index-ABCDEF123.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers["Content-Type"])
        self.assertIn("immutable", headers["Cache-Control"])
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertTrue(headers["ETag"].startswith('"'))
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(body, (self.root / "assets/index-ABCDEF123.js").read_bytes())

    def test_spa_fallback_and_asset_404(self):
        status, _, body = self.request("/some/deep/route")
        self.assertEqual(status, 200)
        self.assertIn(b'id="root"', body)
        status2, _, _ = self.request("/assets/does-not-exist.js")
        self.assertEqual(status2, 404)

    def test_blocked_admin_storage(self):
        for path in ("/admin", "/admin/healthz", "/storage/objects", "/quarantine/x", "/.git/config"):
            status, _, _ = self.request(path)
            self.assertEqual(status, 404, path)

    def test_range_single(self):
        target = self.root / "images/pic.png"
        full = target.read_bytes()
        status, headers, body = self.request("/images/pic.png", headers={"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], f"bytes 0-99/{len(full)}")
        self.assertEqual(len(body), 100)
        self.assertEqual(body, full[:100])
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_range_open_ended_and_suffix(self):
        full = (self.root / "data.json").read_bytes()
        status, headers, body = self.request("/data.json", headers={"Range": f"bytes={len(full)-10}-"})
        self.assertEqual(status, 206)
        self.assertEqual(body, full[-10:])
        self.assertEqual(headers["Content-Range"], f"bytes {len(full)-10}-{len(full)-1}/{len(full)}")
        status2, _, body2 = self.request("/data.json", headers={"Range": "bytes=-5"})
        self.assertEqual(status2, 206)
        self.assertEqual(body2, full[-5:])

    def test_range_unsatisfiable(self):
        status, headers, body = self.request("/data.json", headers={"Range": "bytes=999999999-"})
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], f"bytes */{(self.root / 'data.json').stat().st_size}")
        self.assertEqual(body, b"")

    def test_if_range_with_current_last_modified_honours_range(self):
        _, headers, _ = self.request("/data.json")
        status, _, body = self.request("/data.json", headers={
            "Range": "bytes=0-1", "If-Range": headers["Last-Modified"]})
        self.assertEqual((status, len(body)), (206, 2))
        status, _, body = self.request("/data.json", headers={
            "Range": "bytes=0-1", "If-Range": '"stale"'})
        self.assertEqual(status, 200)

    def test_conditional_get(self):
        _, headers, _ = self.request("/data.json")
        etag = headers["ETag"]
        status, headers2, body = self.request("/data.json", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers2["ETag"], etag)

    def test_traversal_rejected(self):
        for path in (
            "/../../../../etc/passwd",
            "/%2e%2e/%2e%2e/etc/passwd",
            "/..%2f..%2fetc/passwd",
            "/assets/../../package.json",
            "/admin/../index.html",
        ):
            status, _, _ = self.request(path)
            self.assertEqual(status, 404, path)

    def test_post_start_symlink_is_never_followed(self):
        # The origin answers only from its verified snapshot, so an entry added
        # after startup does not exist: never followed, never served.
        index = (self.root / "index.html").read_bytes()
        for name in ("secret-link", "secret-link.txt"):
            link = self.root / name
            link.symlink_to("/etc/passwd")
            try:
                status, _, body = self.request("/" + name)
                self.assertNotIn(b"root:", body)
                if name.endswith(".txt"):
                    self.assertEqual(status, 404)
                else:
                    self.assertEqual((status, body), (200, index))  # SPA shell only
            finally:
                link.unlink()

    def test_head_and_method(self):
        status, headers, body = self.request("/", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), (self.root / "index.html").stat().st_size)
        status2, _, _ = self.request("/", method="POST")
        self.assertEqual(status2, 405)

    def test_healthz(self):
        status, _, body = self.request("/healthz")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["commit"], COMMIT)
        self.assertEqual(data["digest"], self.digest)
        self.assertEqual(data["files"], 8)
        self.assertTrue(data["ready"])
        self.assertEqual(data["integrity"]["state"], "verified")
        self.assertEqual(data["integrity"]["served_from"], "verified-memory-snapshot")
        self.assertIn("origin_can_modify", data["write_boundary"])

    def test_directory_listing_disabled(self):
        status, _, body = self.request("/assets")
        self.assertEqual(status, 404)
        self.assertNotIn(b"index-of", body.lower())

    def test_mime_types(self):
        _, h, _ = self.request("/site.webmanifest")
        self.assertIn("manifest+json", h["Content-Type"])
        _, h2, _ = self.request("/placeholder.svg")
        self.assertIn("image/svg+xml", h2["Content-Type"])
        _, h3, _ = self.request("/images/pic.png")
        self.assertIn("image/png", h3["Content-Type"])


class StartupFailClosedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "release"
        self.root.mkdir()
        Fixture(self.root)

    def assert_refuses(self, *extra):
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, str(SERVE), "--root", str(self.root), "--port", str(port),
             "--bind", "127.0.0.1", *extra],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("server refused to exit; it started instead of failing closed")
        self.assertNotEqual(proc.returncode, 0, "server must refuse an unverified release")
        self.assertIn("verify_failed", err)

    def test_wrong_commit_refuses(self):
        self.assert_refuses("--expected-commit", "b" * 40,
                            "--expected-digest", serve.root_digest(self.root))

    def test_wrong_digest_refuses(self):
        self.assert_refuses("--expected-commit", COMMIT, "--expected-digest", "0" * 64)

    def test_missing_marker_refuses(self):
        (self.root / "release-marker.json").unlink()
        self.assert_refuses("--expected-commit", COMMIT,
                            "--expected-digest", serve.root_digest(self.root))

    def test_symlinked_file_or_directory_at_start_refuses(self):
        for target, name in (("/etc/passwd", "leak.txt"), ("/etc", "etc-dir")):
            link = self.root / name
            link.symlink_to(target)
            try:
                with self.assertRaises(ValueError):
                    serve.root_digest(self.root)
                self.assert_refuses("--expected-commit", COMMIT, "--expected-digest", "0" * 64)
            finally:
                link.unlink()

    def test_fifo_at_start_refuses_without_blocking(self):
        os.mkfifo(self.root / "pipe.js")
        self.assert_refuses("--expected-commit", COMMIT, "--expected-digest", "0" * 64)

    def test_bundle_size_bound_refuses(self):
        self.assert_refuses("--expected-commit", COMMIT, "--expected-digest", serve.root_digest(self.root),
                            "--max-bundle-bytes", "64")

    def test_missing_expected_digest_refuses(self):
        self.assert_refuses("--expected-commit", COMMIT)

    def test_entry_count_and_case_collisions_refuse(self):
        with mock.patch.object(serve, "MAX_FILES", 2):
            with self.assertRaisesRegex(ValueError, "entry limit"):
                serve.root_digest(self.root)
        (self.root / "DATA.json").write_text("collision")
        with self.assertRaisesRegex(ValueError, "duplicate release entry"):
            serve.root_digest(self.root)

    def test_symlink_ancestor_refuses(self):
        alias = Path(self.tmp.name) / "alias"
        alias.symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "ancestry"):
            serve.root_digest(alias / self.root.name)


class CacheControlTest(unittest.TestCase):
    def test_only_content_hashed_names_are_immutable(self):
        immutable = "public, max-age=31536000, immutable"
        self.assertEqual(serve.Release.cache_control("index-ABCDEF123.js"), immutable)
        self.assertEqual(serve.Release.cache_control("vendor-Bx3kq9Za.css"), immutable)
        for name in ("service-worker.js", "sw.js", "index.html", "release-marker.json"):
            self.assertEqual(serve.Release.cache_control(name), "no-cache", name)
        for name in ("app-config.js", "logo-header.svg", "main.js", "icons-dark.png"):
            self.assertEqual(serve.Release.cache_control(name), "public, max-age=3600", name)


def get(port, path, headers=None, method="GET"):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, headers=headers or {})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, dict(resp.getheaders()), body


class ContinuousIntegrityTest(unittest.TestCase):
    """Hostile post-start mutation of the served root, observed over HTTP."""

    INTERVAL = "0.2"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "release"
        self.root.mkdir()
        Fixture(self.root)
        self.digest = serve.root_digest(self.root)
        self.port = free_port()
        # Request logs go to a file: an unread stderr pipe would fill and stall the origin.
        self.log = open(Path(self.tmp.name) / "origin.log", "w+")
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVE), "--root", str(self.root), "--port", str(self.port),
             "--bind", "127.0.0.1", "--expected-commit", COMMIT, "--expected-digest", self.digest,
             "--app", "fixture", "--integrity-interval", self.INTERVAL],
            stdout=subprocess.PIPE, stderr=self.log, text=True,
        )
        self.addCleanup(self._stop)
        line = self.proc.stdout.readline()
        if not line.startswith("{"):
            self.log.seek(0)
            self.fail("origin did not start: " + line + self.log.read())
        self.accepted = {rel: (self.root / rel).read_bytes() for rel in (
            "assets/index-ABCDEF123.js", "data.json", "index.html")}
        _, headers, _ = get(self.port, "/assets/index-ABCDEF123.js")
        self.accepted_etag = headers["ETag"]

    def _stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.log.close()

    def wait_tampered(self, timeout=5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, headers, body = get(self.port, "/healthz")
            data = json.loads(body)
            if status == 503:
                self.assertFalse(data["ready"])
                self.assertEqual(data["status"], "integrity_failure")
                self.assertEqual(data["integrity"]["state"], "tampered")
                self.assertEqual(data["digest"], self.digest)  # what is still served
                self.assertEqual(headers["Cache-Control"], "no-store")
                return data
            self.assertTrue(data["ready"])
            time.sleep(0.05)
        self.fail("origin never reported the on-disk mutation")

    def assert_serves_accepted(self):
        for rel, data in self.accepted.items():
            status, headers, body = get(self.port, "/" + rel)
            self.assertEqual((status, body), (200, data), rel)
        _, headers, _ = get(self.port, "/assets/index-ABCDEF123.js")
        self.assertEqual(headers["ETag"], self.accepted_etag)

    def test_same_size_same_mtime_rewrite_is_not_served_and_fails_readiness(self):
        target = self.root / "assets/index-ABCDEF123.js"
        info = target.stat()
        target.write_bytes(b"alert('x');\n".ljust(info.st_size, b" ")[: info.st_size])
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assert_serves_accepted()
        data = self.wait_tampered()
        self.assertNotEqual(data["integrity"]["disk_digest"], self.digest)
        self.assert_serves_accepted()

    def test_injected_file_is_not_served_and_fails_readiness(self):
        (self.root / "injected.js").write_text("fetch('//attacker')\n")
        status, _, body = get(self.port, "/injected.js")
        self.assertEqual(status, 404)
        self.assertNotIn(b"attacker", body)
        self.wait_tampered()

    def test_deleted_file_keeps_serving_accepted_bytes_and_fails_readiness(self):
        (self.root / "data.json").unlink()
        self.assert_serves_accepted()
        self.wait_tampered()

    def test_symlink_swap_is_not_followed_and_fails_readiness(self):
        target = self.root / "data.json"
        target.unlink()
        target.symlink_to("/etc/passwd")
        status, _, body = get(self.port, "/data.json")
        self.assertEqual((status, body), (200, self.accepted["data.json"]))
        data = self.wait_tampered()
        self.assertIsNone(data["integrity"]["disk_digest"])
        self.assertIn("symlink", data["integrity"]["error"])

    def test_failure_latches_after_restore(self):
        target = self.root / "index.html"
        target.write_bytes(b"<p>defaced</p>")
        self.wait_tampered()
        target.write_bytes(self.accepted["index.html"])
        self.assertEqual(serve.root_digest(self.root), self.digest)
        time.sleep(float(self.INTERVAL) * 4)
        status, _, body = get(self.port, "/healthz")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["integrity"]["state"], "tampered")


def _nobody():
    import pwd

    try:
        return pwd.getpwnam("nobody")
    except KeyError:
        return None


@unittest.skipUnless(os.geteuid() == 0 and _nobody(),
                     "write-denial acceptance needs root to create a foreign-owned release")
class WriteBoundaryAcceptanceTest(unittest.TestCase):
    """Real kernel write denial: release owned by root, origin runs as nobody."""

    def setUp(self):
        self.user = _nobody()
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        os.chmod(base, 0o755)
        self.root = base / "release"
        self.root.mkdir(mode=0o755)
        Fixture(self.root)
        for dirpath, dirnames, filenames in os.walk(self.root):
            for name in dirnames:
                os.chmod(Path(dirpath) / name, 0o755)
            for name in filenames:
                os.chmod(Path(dirpath) / name, 0o644)
        self.digest = serve.root_digest(self.root)
        self.runtime = base / "runtime"
        self.runtime.mkdir(mode=0o700)
        os.chown(self.runtime, self.user.pw_uid, self.user.pw_gid)
        # The checkout's home may not be traversable by nobody (CI runners): run
        # root-owned, read-only copies of the exact scripts under test.
        self.bin = base / "bin"
        self.bin.mkdir(mode=0o755)
        for name in ("serve.py", "promote.py"):
            shutil.copyfile(HERE / name, self.bin / name)
            os.chmod(self.bin / name, 0o644)

    def as_nobody(self, *argv, **kwargs):
        return subprocess.run(list(argv), user=self.user.pw_uid, group=self.user.pw_gid,
                              extra_groups=[], capture_output=True, text=True, timeout=30,
                              env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"}, **kwargs)

    def test_production_admission_promote_and_signed_rollback_fixture(self):
        # Real signatures, files, kernel UID boundary, state switch and replay
        # reservations; only GitHub authentication/enrollment is synthetic.
        import base64
        from types import SimpleNamespace
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from cryptography.exceptions import InvalidSignature
        import promotion_contract as contract
        import production_admission as admission
        import promote
        with tempfile.TemporaryDirectory(prefix="aift-transition-fixture-", dir="/var/lib") as folder:
            base = Path(folder)
            base.chmod(0o755)
            paths = {}
            for name, mode in (("stage_store",0o700),("origin_store",0o755),("runtime",0o700),
                               ("promotion_state",0o700),("aift_os_root",0o755),
                               ("promotion_keys",0o755),("producer_keys",0o755),("verifier_keys",0o755),
                               ("bin",0o755)):
                paths[name] = base / name
                paths[name].mkdir(mode=mode)
            for name in ("serve.py", "promote.py", "promotion_contract.py", "production_admission.py"):
                shutil.copyfile(HERE / name, paths["bin"] / name)
                (paths["bin"] / name).chmod(0o644)
            def private(name, data):
                path = base / name
                path.write_bytes(data)
                path.chmod(0o600)
                return path
            key = b"fixture-only-stage-secret-32-bytes"
            paths["stage_receipt_key_file"] = private("stage-key", key)
            paths["app_key_file"] = private("fixture-app-key", b"not-a-live-app-credential")
            private_keys = [Ed25519PrivateKey.generate() for _ in range(3)]
            roles = []
            for k, host in zip(private_keys, ("promotion", "producer", "verifier")):
                pub = k.public_key()
                kid = hashlib.sha256(pub.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest()
                registry = mock.Mock()
                registry.keys = {kid:pub}
                registry.hosts = {kid:host}
                registry.host_of.side_effect = registry.hosts.get
                def verify(data, signature, key_id, keys=registry.keys):
                    try:
                        keys[key_id].verify(base64.b64decode(signature, validate=True), data)
                        return True
                    except (InvalidSignature, ValueError, KeyError):
                        return False
                registry.verify.side_effect = verify
                roles.append(registry)
            role_paths = dict(zip((paths["promotion_keys"],paths["producer_keys"],paths["verifier_keys"]),roles))
            api = mock.Mock()
            main_sha = [COMMIT]
            api.request.side_effect = lambda *args: {"ref":"refs/heads/main",
                                                   "object":{"type":"commit","sha":main_sha[0]}}
            broker = mock.Mock()
            broker._read_private_key.side_effect = lambda path: path.read_bytes()
            broker._app_api.return_value = (api, object())
            broker._trusted_registry.side_effect = lambda path, evidence: role_paths[path]
            def release(sha):
                source = paths["stage_store"] / ("building-" + sha)
                source.mkdir(mode=0o700)
                Fixture(source)
                (source / "release-marker.json").write_text(json.dumps({"commit":sha,"repository":contract.REPO}))
                files = [{"path":p.relative_to(source).as_posix(),"size":p.stat().st_size,
                          "sha256":contract.digest(p.read_bytes())}
                         for p in source.rglob("*") if p.is_file()]
                raw = contract.canonical({"schema":"aift.public-artifact-preflight.v1","passed":True,
                                          "errors":[],"files":files})
                subject = dict(repository=contract.REPO,ref="refs/heads/main",sha=sha,
                               bundle_id=sha+"-1-1",bundle_sha256="c"*64,
                               preflight_sha256=contract.digest(raw),
                               served_root_sha256=serve.root_digest(source),
                               verification_receipt_sha256="d"*64)
                name = sha + "-" + subject["preflight_sha256"]
                staged = paths["stage_store"] / name
                source.rename(staged)
                receipt = dict(schema="aift.cortex.broker-stage-receipt.v1",outcome="STAGED_NOT_PUBLISHED",
                               fixture_only=False,release_authorized=False,commit=sha,staged_path=str(staged),
                               provenance={"producer_key_id":next(iter(roles[1].keys)),
                                           "verifier_key_id":next(iter(roles[2].keys)),
                                           "verifier_envelope_sha256":subject["verification_receipt_sha256"]},
                               **{k:v for k,v in subject.items() if k!="sha"})
                receipt["stage_receipt_mac"] = contract.stage_mac(receipt,key)
                return (subject, private("receipt-"+sha,contract.canonical(receipt)),
                        private("preflight-"+sha,raw), paths["origin_store"]/name)
            first, second = release(COMMIT), release("b"*40)
            started = []
            real_start = promote.start_origin
            def start(*args, **kw):
                proc = real_start(*args, **kw)
                started.append(proc)
                return proc
            state_path = promote.state_path(paths["runtime"], "fixture-production")
            def transition(data, current, rollback=False):
                subject, receipt, preflight, target = data
                now = int(time.time())
                statement = dict(subject,schema=contract.ROLLBACK_SCHEMA if rollback else contract.SCHEMA,
                                 action="rollback" if rollback else "promote",
                                 key_id=next(iter(roles[0].keys)),host="promotion",issued_at=now,expires_at=now+60)
                domain = contract.ROLLBACK_DOMAIN if rollback else contract.DOMAIN
                if rollback:
                    statement.update(main_sha=main_sha[0],active_sha=current["commit"],
                                     active_root_sha256=current["digest"],active_transition_id=current["transition_id"])
                envelope = {"statement":statement,"signature":base64.b64encode(
                            private_keys[0].sign(domain+contract.canonical(statement))).decode()}
                args = SimpleNamespace(**{k:v for k,v in paths.items() if k!="bin"},
                    origin_user=self.user.pw_name,fixture_mode=False,production=True,
                    allow_origin_writable_root=False,rollback=rollback,stage_receipt=receipt,preflight=preflight,
                    promotion_authorization=private("transition-auth",contract.canonical(envelope)),
                    bundle=None if rollback else target,expected_commit=subject["sha"],
                    expected_digest=subject["served_root_sha256"],app="fixture-production",
                    candidate_port=free_port(),health_timeout=8,drain_grace=0.1)
                with promote.promotion_lock(args.runtime,args.app):
                    args.admission = admission.Admission(args,current)
                    result = promote.rollback(args) if rollback else promote.promote(args)
                self.assertEqual(result,0)
                state = promote.read_state(state_path)
                self.assertEqual(state["promotion_subject"],subject)
                self.assertFalse(state["fixture_only"])
                self.assertEqual(state["process_identity"]["uid"],self.user.pw_uid)
                self.assertEqual(state["digest"],subject["served_root_sha256"])
                self.assertTrue(contract.valid_hash(state["transition_id"]))
                self.assertFalse(promote.pending_path(state_path).exists())
                receipt = state_path.parent / "transitions" / (state["transition_id"] + ".json")
                self.assertEqual(json.loads(receipt.read_text())["outcome"], "ACTIVE_DRAIN_CONFIRMED")
                self.assertEqual(get(state["port"],"/healthz")[0],200)
                return state
            try:
                with mock.patch.object(admission,"HERE",paths["bin"]), \
                     mock.patch.object(admission,"load_broker",return_value=broker), \
                     mock.patch.object(promote,"SERVE",paths["bin"]/"serve.py"), \
                     mock.patch.object(promote,"start_origin",side_effect=start):
                    active_a = transition(first,None)
                    main_sha[0] = second[0]["sha"]
                    active_b = transition(second,active_a)
                    rolled = transition(first,active_b,rollback=True)
                    self.assertEqual(rolled["previous_promotion_subject"],second[0])
                    self.assertEqual(rolled["promotion_action"],"rollback")
                    self.assertTrue((paths["promotion_state"] /
                                     (active_b["transition_id"]+".rollback-reserved.json")).is_file())
                    self.assertEqual(len(list(paths["promotion_state"].glob("*.promotion-reserved.json"))),2)
                    self.assertGreaterEqual(api.request.call_count,6)
            finally:
                for proc in started:
                    promote.stop_process(proc,2)

    def test_production_installs_read_only_origin_and_launches_distinct_uid(self):
        # Actual root-owned installation under trusted ancestry. No live App
        # keys or route changes: this tests the physical filesystem/uid seam.
        import production_admission
        import promote
        with tempfile.TemporaryDirectory(prefix="aift-origin-fixture-", dir="/var/lib") as folder:
            base = Path(folder)
            base.chmod(0o755)
            source = base / "private-stage"
            source.mkdir(mode=0o700)
            Fixture(source)
            store = base / "origins"
            store.mkdir(mode=0o755)
            target = store / "accepted"
            digest = serve.root_digest(source)
            production_admission.install_verified_root(source, target, digest)
            self.assertEqual(serve.root_digest(target), digest)
            self.assertEqual(target.stat().st_mode & 0o777, 0o555)
            self.assertEqual((target / "index.html").stat().st_mode & 0o777, 0o444)
            proc = subprocess.Popen([sys.executable, "-B", str(self.bin / "serve.py"),
                                     "--root", str(target), "--port", str(port := free_port()),
                                     "--expected-commit", COMMIT, "--expected-digest", digest],
                                    user=self.user.pw_uid, group=self.user.pw_gid, extra_groups=[],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                health = promote.wait_ready(port, COMMIT, digest, 8, proc)
                self.assertFalse(health["write_boundary"]["origin_can_modify"])
                self.assertEqual(health["write_boundary"]["origin_uid"], self.user.pw_uid)
                self.assertEqual(promote.process_identity(proc.pid)["uid"], self.user.pw_uid)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=10)

    def test_writable_ancestor_and_permission_only_degradation(self):
        # Real uid and permissions; no bind mount capability required.
        code = (
            "import sys,json,os\n"
            "sys.path.insert(0,sys.argv[1]); import serve\n"
            "r=serve.Release(serve.Path(sys.argv[2]),sys.argv[3],serve.REPO_DEFAULT,sys.argv[4])\n"
            "print(json.dumps(r.boundary()),flush=True)\n"
            "sys.stdin.readline()\n"
            "print(json.dumps(r.check_disk()),flush=True)\n")
        proc = subprocess.Popen([sys.executable, "-B", "-I", "-c", code, str(self.bin),
                                 str(self.root), COMMIT, self.digest],
                                user=self.user.pw_uid, group=self.user.pw_gid, extra_groups=[],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            first = json.loads(proc.stdout.readline())
            self.assertFalse(first["origin_can_modify"])
            os.chmod(self.root.parent, 0o777)
            proc.stdin.write("\n")
            proc.stdin.flush()
            after = json.loads(proc.stdout.readline())
            self.assertEqual(after["state"], "tampered")
            self.assertEqual(after["disk_digest"], self.digest)
            self.assertIn("write boundary degraded", after["error"])
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)

    def test_origin_cannot_modify_and_promotion_accepts_without_opt_out(self):
        writer = self.as_nobody(sys.executable, "-I", "-c", (
            "import os,sys\n"
            "r=sys.argv[1]\n"
            "for f in (lambda: open(r+'/index.html','ab'), lambda: open(r+'/new.js','w'),"
            " lambda: os.chmod(r+'/index.html',0o666), lambda: os.rename(r, r+'.x')):\n"
            "    try: f(); print('WROTE'); sys.exit(1)\n"
            "    except PermissionError: pass\n"
            "print('DENIED')"), str(self.root))
        self.assertEqual(writer.stdout.strip(), "DENIED", writer.stdout + writer.stderr)
        port = free_port()
        result = self.as_nobody(
            sys.executable, "-B", str(self.bin / "promote.py"), "--fixture-mode", "--runtime", str(self.runtime),
            "--app", "fixture", "--bundle", str(self.root), "--expected-commit", COMMIT,
            "--expected-digest", self.digest, "--candidate-port", str(port))
        state_file = self.runtime / "apps" / "fixture" / "active.json"
        try:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            status, _, body = get(port, "/healthz")
            data = json.loads(body)
            self.assertEqual(status, 200)
            self.assertFalse(data["write_boundary"]["origin_can_modify"])
            self.assertEqual(data["write_boundary"]["origin_uid"], self.user.pw_uid)
            state = json.loads(state_file.read_text())
            self.assertFalse(state["health"]["write_boundary"]["origin_can_modify"])
            self.assertEqual(state["digest"], self.digest)
        finally:
            if state_file.exists():
                pid = json.loads(state_file.read_text()).get("pid")
                if isinstance(pid, int):
                    try:
                        os.kill(pid, subprocess.signal.SIGTERM)
                    except ProcessLookupError:
                        pass


@unittest.skipUnless(os.environ.get("AIFT_CORTEX_STAGE"), "real staged Cortex bundle not present")
class CortexBundleTest(unittest.TestCase):
    def test_real_staged_bundle(self):
        root = Path(os.environ["AIFT_CORTEX_STAGE"])
        commit = os.environ.get("AIFT_CORTEX_COMMIT", "72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae")
        digest = serve.root_digest(root)
        port = free_port()
        proc = subprocess.Popen(
            [sys.executable, str(SERVE), "--root", str(root), "--port", str(port),
             "--bind", "127.0.0.1", "--expected-commit", commit, "--expected-digest", digest],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (proc.poll() is None and proc.terminate()) or proc.wait(timeout=10))
        line = proc.stdout.readline()
        self.assertTrue(line.startswith("{"), line)
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertIn(b'id="root"', body)
        conn.close()
        # Deep link and the release marker must both resolve.
        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", path)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, data

        status, body = get("/library/some-page")
        self.assertEqual(status, 200)
        self.assertIn(b'id="root"', body)
        status, body = get("/release-marker.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["commit"], commit)


if __name__ == "__main__":
    unittest.main(verbosity=2)