"""Synthetic fixtures for the offline V22 verifier; no live server or secrets."""
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "backup_verifier", Path(__file__).resolve().parents[1] / "scripts/aift-verify-backup.py")
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


class BackupVerification(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "native-registry").mkdir()
        (self.root / "native-registry/sites.json").write_text("{}")
        db = sqlite3.connect(self.root / "jobs.sqlite3")
        try:
            db.executescript("CREATE TABLE jobs(id); CREATE TABLE receipts(id);"
                             "INSERT INTO jobs VALUES(1); INSERT INTO receipts VALUES(1);")
        finally:
            db.close()
        self.manifest = {name: verifier.digest(self.root / name)
                         for name in ("jobs.sqlite3", "native-registry/sites.json")}
        self.write_manifest()

    def write_manifest(self):
        (self.root / "SHA256.json").write_text(json.dumps(self.manifest))

    def test_valid_snapshot(self):
        result = verifier.verify(self.root)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual((result["jobs"], result["receipts"]), (1, 1))
        self.assertFalse(result["manifest_authenticated"])
        self.assertFalse(result["restore_executed"])
        self.assertFalse(result["receipt_chain_verified"])

    def test_tamper(self):
        (self.root / "native-registry/sites.json").write_text("bad")
        with self.assertRaises(ValueError):
            verifier.verify(self.root)

    def test_unexpected_file(self):
        (self.root / "extra").touch()
        with self.assertRaises(ValueError):
            verifier.verify(self.root)

    def test_traversal(self):
        self.manifest["../outside"] = "0" * 64
        self.write_manifest()
        with self.assertRaises(ValueError):
            verifier.verify(self.root)

    def test_symlink(self):
        (self.root / "link").symlink_to(self.root / "jobs.sqlite3")
        with self.assertRaises(ValueError):
            verifier.verify(self.root)

    def test_sidecar(self):
        sidecar = self.root / "jobs.sqlite3-wal"
        sidecar.touch()
        self.manifest[sidecar.name] = verifier.digest(sidecar)
        self.write_manifest()
        with self.assertRaises(ValueError):
            verifier.verify(self.root)


if __name__ == "__main__":
    unittest.main()
