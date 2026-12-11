import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GENERATOR = Path(__file__).resolve().parent / "generate.py"


class ComposeModuleTest(unittest.TestCase):
    def test_generated_compose_is_valid_and_hardened(self):
        out = Path(tempfile.mkdtemp()) / "compose.json"
        subprocess.run([sys.executable, str(GENERATOR), "--output", str(out)],
                       check=True, capture_output=True, text=True)
        env = os.environ.copy()
        env.update({
            "AIFT_PEER_TOKEN": "test-peer-token",
            "AIFT_CORTEX_COMMIT": "72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae",
            "AIFT_CORTEX_DIGEST": "36aa14fc5521146504223ee96f161d82f8d35bd81a4d3a42e67763117e8a7d0a",
            "AIFT_KUBO_IMAGE": "ipfs/kubo:0.43.2",
        })
        configured = subprocess.run(
            ["docker", "compose", "-f", str(out), "config", "--quiet"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(configured.returncode, 0, configured.stderr)
        data = json.loads(out.read_text())
        services = data["services"]
        for name in ("kubo", "object-storage", "cortex-serve", "gateway"):
            unit = services[name]
            self.assertEqual(unit["restart"], "unless-stopped")
            self.assertTrue(unit["mem_limit"])
            self.assertTrue(unit["cpus"])
            self.assertEqual(unit["stop_grace_period"], "20s")
            self.assertTrue(unit["healthcheck"]["test"])
        self.assertEqual(services["gateway"]["depends_on"]["cortex-serve"]["condition"],
                         "service_healthy")
        self.assertEqual(services["object-storage"]["depends_on"]["kubo"]["condition"],
                         "service_healthy")
        self.assertIn("production", services["gateway"]["profiles"])
        self.assertIn("storage", services["object-storage"]["profiles"])


if __name__ == "__main__":
    unittest.main(verbosity=2)