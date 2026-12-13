"""Actual loopback encrypted object-service round trips; no live deployment."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "storage"))
import cortex_transfer as transfer
from test_objects import Node, free_port


class CortexTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.node = Node(cls.root / "objects", free_port(), "transport-fixture",
                        tenants={"write-fixture": {"tenant": "cortex", "write": True},
                                 "read-fixture": {"tenant": "cortex"},
                                 "other-fixture": {"tenant": "other", "write": True}}).start()

    @classmethod
    def tearDownClass(cls):
        cls.node.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.tmpcase = tempfile.TemporaryDirectory(dir=self.root)
        self.case = Path(self.tmpcase.name)
        self.source = self.case / "bundle"
        self.source.mkdir(mode=0o700)
        (self.source / "dist").mkdir()
        self.quarantine = self.case / "quarantine"
        self.quarantine.mkdir(mode=0o700)
        self.commit = "a" * 40
        (self.source / "commit.txt").write_text(self.commit + "\n")
        (self.source / "preflight.json").write_text('{"fixture":true}')
        (self.source / "dist/index.html").write_text("<p>transport fixture</p>")
        (self.source / "dist/release-marker.json").write_text(json.dumps(
            {"commit": self.commit, "repository": transfer.REPO}))
        (self.source / "dist/empty.txt").touch()
        self.subject = {"repository": transfer.REPO, "ref": "refs/heads/main",
                        "sha": self.commit, "bundle_id": self.commit + "-1-1",
                        "bundle_sha256": transfer.bundle_digest(self.source)}
        self.base = f"http://127.0.0.1:{self.node.port}"
        self.writer = self.client("write-fixture")
        self.reader = self.client("read-fixture")

    def tearDown(self):
        self.tmpcase.cleanup()

    def client(self, token):
        path = self.case / (token + ".token")
        path.write_text(token)
        path.chmod(0o600)
        return transfer.Objects(self.base, path)

    def test_real_roundtrip_and_no_overwrite(self):
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        self.assertEqual(receipt["outcome"], "STORED_AND_READ_BACK")
        self.assertFalse(receipt["release_authorized"])
        manifest = receipt["manifest_sha256"]
        restored = transfer.restore_bundle(self.quarantine, self.subject, manifest, self.reader)
        self.assertEqual(restored["outcome"], "QUARANTINED_NOT_ACCEPTED")
        self.assertFalse(restored["release_authorized"])
        target = self.quarantine / self.subject["bundle_id"]
        self.assertEqual(transfer.bundle_digest(target), self.subject["bundle_sha256"])
        self.assertEqual((target / "dist/empty.txt").read_bytes(), b"")
        with self.assertRaisesRegex(transfer.Rejected, "already quarantined"):
            transfer.restore_bundle(self.quarantine, self.subject, manifest, self.reader)

    def test_intermediate_symlink_quarantine_is_rejected(self):
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        alias = self.case / "alias"
        alias.symlink_to(self.case, target_is_directory=True)
        with self.assertRaises((OSError, transfer.Rejected)):
            transfer.restore_bundle(alias / "quarantine", self.subject,
                                    receipt["manifest_sha256"], self.reader)
        self.assertEqual(list(self.quarantine.iterdir()), [])

    def test_ancestor_replacement_cannot_redirect_restore(self):
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        ancestor = self.case / "parent"
        ancestor.mkdir(mode=0o700)
        root = ancestor / "quarantine"
        root.mkdir(mode=0o700)
        moved = self.case / "original-parent"
        replacement = self.case / "replacement"
        replacement.mkdir(mode=0o700)
        (replacement / "quarantine").mkdir(mode=0o700)
        reader = self.reader
        class SwappingReader:
            count = 0
            def get(inner, digest, limit):
                inner.count += 1
                data = reader.get(digest, limit)
                if inner.count == 2:
                    ancestor.rename(moved)
                    ancestor.symlink_to(replacement, target_is_directory=True)
                return data
        with self.assertRaises((OSError, transfer.Rejected)):
            transfer.restore_bundle(root, self.subject, receipt["manifest_sha256"],
                                    SwappingReader())
        self.assertEqual(list((replacement / "quarantine").iterdir()), [])
        self.assertFalse((moved / "quarantine" / self.subject["bundle_id"]).exists())
        self.assertFalse(any(p.name.startswith(".incoming-")
                             for p in (moved / "quarantine").iterdir()))

    def test_atomic_no_replace_does_not_replace_empty_directory(self):
        with transfer.pinned_private_root(self.quarantine) as fd:
            os.mkdir("source", dir_fd=fd)
            os.mkdir("target", dir_fd=fd)
            before = os.stat("target", dir_fd=fd).st_ino
            with self.assertRaisesRegex(transfer.Rejected, "already quarantined"):
                transfer.rename_no_replace(fd, "source", "target")
            self.assertEqual(os.stat("target", dir_fd=fd).st_ino, before)
            self.assertTrue((self.quarantine / "source").is_dir())

    def test_mutation_and_symlink_are_rejected_before_upload(self):
        (self.source / "dist/index.html").write_text("tampered")
        with self.assertRaisesRegex(transfer.Rejected, "bundle digest mismatch"):
            transfer.export_bundle(self.source, self.subject, self.writer)
        (self.source / "dist/index.html").unlink()
        (self.source / "dist/index.html").symlink_to("../commit.txt")
        with self.assertRaises((OSError, transfer.Rejected)):
            transfer.export_bundle(self.source, self.subject, self.writer)

    def test_other_tenant_and_read_only_writer_are_rejected(self):
        import urllib.error
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        other = self.client("other-fixture")
        with self.assertRaises(urllib.error.HTTPError) as denied:
            transfer.restore_bundle(self.quarantine, self.subject, receipt["manifest_sha256"], other)
        self.assertEqual(denied.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as readonly:
            transfer.export_bundle(self.source, self.subject, self.reader)
        self.assertEqual(readonly.exception.code, 403)
        self.assertFalse((self.quarantine / self.subject["bundle_id"]).exists())

    def test_identical_bundle_can_be_stored_by_two_tenants(self):
        other = self.client("other-fixture")
        (self.source / "dist/index.html").write_text("<p>two-tenant isolated fixture</p>")
        self.subject["bundle_sha256"] = transfer.bundle_digest(self.source)
        first = transfer.export_bundle(self.source, self.subject, other)
        second = transfer.export_bundle(self.source, self.subject, self.writer)
        self.assertEqual(first["manifest_sha256"], second["manifest_sha256"])
        self.assertEqual(first["outcome"], "STORED_AND_READ_BACK")
        self.assertEqual(second["outcome"], "STORED_AND_READ_BACK")
        digest = second["manifest_sha256"]
        self.assertEqual(other.get(digest, transfer.MAX_MANIFEST),
                         self.reader.get(digest, transfer.MAX_MANIFEST))
        restored = transfer.restore_bundle(self.quarantine, self.subject, digest, self.reader)
        self.assertEqual(restored["outcome"], "QUARANTINED_NOT_ACCEPTED")
        self.assertFalse(restored["release_authorized"])

    def test_malicious_manifest_path_never_materializes(self):
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        manifest = transfer.decode(self.reader.get(receipt["manifest_sha256"], transfer.MAX_MANIFEST))
        manifest["files"].append({"name": "dist/../../escape", "size": 0,
                                  "sha256": hashlib.sha256(b"").hexdigest()})
        bad = self.writer.put(transfer.canonical(manifest))
        with self.assertRaisesRegex(transfer.Rejected, "unsafe inventory path"):
            transfer.restore_bundle(self.quarantine, self.subject, bad, self.reader)
        self.assertFalse((self.case / "escape").exists())
        self.assertFalse((self.quarantine / self.subject["bundle_id"]).exists())

    def test_subject_and_token_permissions_and_origin_are_bound(self):
        receipt = transfer.export_bundle(self.source, self.subject, self.writer)
        altered = dict(self.subject, bundle_sha256="0" * 64)
        with self.assertRaisesRegex(transfer.Rejected, "manifest subject mismatch"):
            transfer.restore_bundle(self.quarantine, altered, receipt["manifest_sha256"], self.reader)
        token = self.case / "unsafe.token"
        token.write_text("synthetic")
        token.chmod(0o644)
        with self.assertRaisesRegex(transfer.Rejected, "owner-private"):
            transfer.Objects(self.base, token)
        with self.assertRaisesRegex(transfer.Rejected, "loopback"):
            transfer.Objects("http://example.invalid:80", token)


if __name__ == "__main__":
    unittest.main(verbosity=2)
