"""Static module contract; no Docker or network required."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "ops/network"

class NetworkComposeTests(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads((MODULE / "compose.yml").read_text())
        self.start = (MODULE / "start.sh").read_text()
    def test_private_and_digest_pinned(self):
        self.assertTrue(self.doc["networks"]["private"]["internal"])
        self.assertEqual(set(self.doc["services"]), {"node-a", "node-b"})
        for service in self.doc["services"].values():
            self.assertEqual(service["image"], "ipfs/kubo@${AIFT_KUBO_IMAGE_DIGEST:-sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b}")
            self.assertEqual(service["networks"], ["private"])
            self.assertNotIn("ports", service)
            self.assertNotIn("network_mode", service)
            self.assertEqual(service["environment"]["LIBP2P_FORCE_PNET"], "1")
    def test_isolation(self):
        for service in self.doc["services"].values():
            self.assertTrue(service["read_only"])
            self.assertEqual(service["cap_drop"], ["ALL"])
            self.assertIn("no-new-privileges:true", service["security_opt"])
            self.assertEqual(service["restart"], "no")
            self.assertEqual(service["pids_limit"], 128)
            self.assertNotIn("privileged", service)
            self.assertNotIn("cap_add", service)
            self.assertNotIn("docker.sock", str(service))
            self.assertTrue(service["volumes"][1]["read_only"])
            self.assertTrue(all(not v["bind"]["create_host_path"] for v in service["volumes"]))
        self.assertNotEqual(self.doc["services"]["node-a"]["volumes"][0]["source"], self.doc["services"]["node-b"]["volumes"][0]["source"])
        self.assertEqual(self.doc["services"]["node-b"]["profiles"], ["lab"])
    def test_two_peer_lab_profile_and_readme_commands(self):
        self.assertEqual(self.doc["services"]["node-b"]["profiles"], ["lab"])
        for service in self.doc["services"].values():
            self.assertIn("command", service)
            self.assertEqual(service["command"], [])
        readme = (MODULE / "README.md").read_text()
        self.assertIn("--profile lab -f compose.yml config --quiet", readme)
        self.assertIn("--profile lab -f compose.yml up -d", readme)
        self.assertIn("--profile lab -f compose.yml down", readme)
        smoke = (MODULE / "smoke.sh").read_text()
        self.assertIn("--profile lab", smoke)
    def test_private_config(self):
        for line in ("AutoConf.Enabled false", "Bootstrap '[]'", "Routing.Type", "Discovery.MDNS.Enabled false", "Swarm.DisableNatPortMap true", "Addresses.API /ip4/127.0.0.1/tcp/5001", "Addresses.Gateway '[]'", "cmp -s", "exec ipfs daemon"):
            self.assertIn(line, self.start)
    def test_smoke_not_physical_claim(self):
        smoke = (MODULE / "smoke.sh").read_text()
        self.assertIn("pin add", smoke)
        self.assertIn("stop node-a", smoke)
        self.assertIn("stop node-b", smoke)
        self.assertIn("--pull never", smoke)
        self.assertIn("same-host containers only", smoke)

if __name__ == "__main__":
    unittest.main()
