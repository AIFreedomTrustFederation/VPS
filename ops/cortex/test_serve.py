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

    def test_symlink_escape_rejected(self):
        link = self.root / "secret-link"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to("/etc/passwd")
        try:
            status, _, body = self.request("/secret-link")
            self.assertEqual(status, 404)
            self.assertNotIn(b"root:", body)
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