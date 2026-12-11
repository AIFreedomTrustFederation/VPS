import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "storage"))
from test_objects import Node, free_port  # noqa: E402

INGEST = Path(__file__).resolve().parent / "ingest.py"


class IngestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile

        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.node = Node(cls.root / "store", free_port(), "node-ingest",
                        tenants={"t-alice": {"tenant": "alice", "write": True},
                                 "t-admin": {"tenant": "ops", "admin": True, "write": True}}
                        ).start()
    @classmethod
    def tearDownClass(cls):
        cls.node.stop()
        cls.tmp.cleanup()

    def _manifest(self, artifacts, commit="c" * 40):
        return {
            "schema": "aift.release-manifest.v1",
            "repository": "AIFreedomTrustFederation/c-848263",
            "commit": commit,
            "tag": "test/v1",
            "class": "public",
            "artifacts": artifacts,
        }

    def _source(self, files: dict[str, bytes]) -> Path:
        source = self.root / "src"
        source.mkdir(exist_ok=True)
        artifacts = []
        for name, data in files.items():
            path = source / name
            path.write_bytes(data)
            artifacts.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(),
                              "size": len(data)})
        manifest = self._manifest(artifacts)
        (source / "manifest.json").write_text(json.dumps(manifest))
        return source

    def _ingest(self, source: Path, out: Path):
        return subprocess.run(
            [sys.executable, str(INGEST), "--manifest", str(source / "manifest.json"),
             "--source-dir", str(source), "--storage", f"http://127.0.0.1:{self.node.port}",
             "--token", "t-alice", "--tenant", "alice", "--out", str(out)],
            capture_output=True, text=True,
        )

    def test_ingest_verifies_and_stores(self):
        source = self._source({"index.html": b"<h1>hello</h1>", "app.js": b"console.log(1)"})
        out = self.root / "receipt.json"
        result = self._ingest(source, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(out.read_text())
        self.assertEqual(len(receipt["artifacts"]), 2)
        for item in receipt["artifacts"]:
            self.assertEqual(item["object_id"], item["sha256"])
            status, _, body = self.node.req("GET", f"/v1/objects/{item['object_id']}", "t-alice")
            self.assertEqual(status, 200)
            self.assertEqual(body, (source / item["name"]).read_bytes())
        self.assertEqual(receipt["commit"], "c" * 40)

    def test_tampered_artifact_aborts_before_storage(self):
        source = self._source({"index.html": b"original", "app.js": b"original-js"})
        before = json.loads(self.node.req("GET", "/v1/objects?limit=100", "t-alice")[2])["count"]
        (source / "app.js").write_bytes(b"ORIGINAL-JS")  # same length, different bytes
        out = self.root / "receipt-tampered.json"
        result = self._ingest(source, out)
        self.assertEqual(result.returncode, 4)
        self.assertIn("sha256 mismatch", result.stderr)
        self.assertFalse(out.exists(), "no receipt may be written on rejection")
        after = json.loads(self.node.req("GET", "/v1/objects?limit=100", "t-alice")[2])["count"]
        self.assertEqual(before, after, "rejected ingest must not store artifacts")

    def test_missing_artifact_aborts(self):
        source = self._source({"index.html": b"ok", "app.js": b"js"})
        (source / "app.js").unlink()
        result = self._ingest(source, self.root / "receipt-missing.json")
        self.assertEqual(result.returncode, 4)
        self.assertIn("missing or unsafe artifact", result.stderr)

    def test_tamper_after_download_via_github_mode_is_same_verifier(self):
        # The GitHub mode reuses the same verify() before any upload; exercise the
        # verifier directly with a manifest that does not match the source.
        source = self._source({"a.txt": b"aaa"})
        manifest = json.loads((source / "manifest.json").read_text())
        manifest["artifacts"][0]["sha256"] = "0" * 64
        bad = self.root / "bad-manifest.json"
        bad.write_text(json.dumps(manifest))
        result = subprocess.run(
            [sys.executable, str(INGEST), "--manifest", str(bad), "--source-dir", str(source),
             "--storage", f"http://127.0.0.1:{self.node.port}", "--token", "t-alice",
             "--tenant", "alice", "--out", str(self.root / "r.json")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 4)
        self.assertIn("sha256 mismatch", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)