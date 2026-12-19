"""Cortex promotion must run inside a 600s lease when ULP-002 is enabled.

The promotion itself is not exercised here; the lease wiring is: the CLI must
acquire a deploy:cortex lease before calling promote, pass it into the receipt
and release it on exit. The fake AS is used so the test is hermetic.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from ulp002_fake_as import FakeUlpServer  # noqa: E402


def _load_promote():
    path = Path(__file__).resolve().parent / "promote.py"
    spec = importlib.util.spec_from_file_location("cortex_promote_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CortexLeaseWiringTest(unittest.TestCase):
    def test_main_acquires_release_and_passes_lease_to_promote(self) -> None:
        fake = FakeUlpServer().start()
        self.addCleanup(fake.stop)
        tmp = Path(tempfile.mkdtemp(prefix="aift-cortex-lease-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        bundle = tmp / "bundle"
        bundle.mkdir()
        (bundle / "index.html").write_text("<p>ok</p>\n", encoding="utf-8")
        token = tmp / "token.json"
        token.write_text(json.dumps({
            "client_id": "cortex-client",
            "refresh_token": "fake-refresh-token",
            "access_token": "",
            "expires_at": 0,
        }), encoding="utf-8")
        os.chmod(token, 0o600)
        received: dict = {}

        promote_module = _load_promote()
        real_promote = promote_module.promote

        def stub(args, lease=None):
            received["args"] = args
            received["lease"] = lease
            (tmp / "promote-called.json").write_text(json.dumps({"lease": lease}), encoding="utf-8")
            return 0

        promote_module.promote = stub
        old_argv = sys.argv
        sys.argv = [
            "promote.py",
            "--runtime", str(tmp / "runtime"),
            "--app", "test",
            "--bundle", str(bundle),
            "--expected-commit", "a" * 40,
            "--ulp002-base", fake.base_url,
            "--ulp002-client-id", "cortex-client",
            "--ulp002-token-file", str(token),
        ]
        try:
            rc = promote_module.main()
        finally:
            sys.argv = old_argv
            promote_module.promote = real_promote
        self.assertEqual(rc, 0)
        self.assertIn("lease", received)
        self.assertEqual(received["lease"]["scope"], "deploy:cortex")
        self.assertEqual(received["lease"]["revision"], "a" * 40)
        self.assertEqual(received["lease"]["state"], "active")
        events = [e.get("event") for e in fake.events]
        self.assertIn("begin", events)
        self.assertIn("end", events)
        self.assertEqual(fake.lease["state"], "released")
        self.assertEqual(fake.session["state"], "ended")


if __name__ == "__main__":
    unittest.main(verbosity=2)