"""Static security-contract tests for ops/mail; never run Docker or modify the host."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIL = ROOT / "ops/mail"
COMPOSE = MAIL / "compose.yml"


class MailComposeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE.read_text(encoding="utf-8")
        cls.services = re.split(r"\n  (?=[a-z]+:\n)", cls.text.split("services:\n", 1)[1])

    def service(self, name):
        for block in self.services:
            if block.lstrip().startswith(f"{name}:"):
                return block
        self.fail(f"service {name} missing")

    def test_images_are_operator_digest_pinned(self):
        self.assertIn("r.xmox.nl/mox@${AIFT_MOX_IMAGE_DIGEST:?", self.text)
        self.assertIn("node@${AIFT_NODE_IMAGE_DIGEST:?", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s*image:\s*\S+:latest")
        self.assertNotIn("mox:latest", self.text)

    def test_no_docker_published_ports(self):
        # Published ports bypass ufw; both services use host networking instead.
        self.assertNotRegex(self.text, r"(?m)^\s*ports:")
        self.assertEqual(self.text.count("network_mode: host"), 2)

    def test_hardening_on_every_service(self):
        for name in ("mox", "relay"):
            block = self.service(name)
            for phrase in ("read_only: true", "cap_drop:", "- ALL", "no-new-privileges:true", "pids_limit:", "mem_limit:"):
                with self.subTest(service=name, phrase=phrase):
                    self.assertIn(phrase, block)

    def test_relay_is_loopback_unprivileged_and_has_no_caps(self):
        block = self.service("relay")
        self.assertIn('MAIL_RELAY_LISTEN_HOST: "127.0.0.1"', block)
        self.assertIn('user: "10001:10001"', block)
        self.assertNotIn("cap_add", block)
        self.assertIn('MOX_WEBAPI_URL: "http://127.0.0.1:1080/webapi/v0/"', block)
        self.assertIn(":/run/aift-mail:ro", block)

    def test_workload_identity_is_off_by_default_and_registry_is_read_only(self):
        block = self.service("relay")
        self.assertIn('MAIL_WORKLOAD_REGISTRY_FILE: "${AIFT_MAIL_WORKLOAD_REGISTRY_FILE:-}"', block)
        self.assertIn("/workloads:/etc/aift-mail-workloads:ro", block)

    def test_no_secret_values_or_dangerous_mounts(self):
        self.assertNotIn("/var/run/docker.sock", self.text)
        self.assertNotIn(".ssh", self.text)
        # Secrets are passed as file paths only.
        for key in re.findall(r"(?m)^\s+([A-Z_]*(?:SECRET|TOKEN|PASSWORD|KEY)[A-Z_]*):", self.text):
            with self.subTest(key=key):
                self.assertTrue(key.endswith("_FILE"), key)

    def test_templates_and_tree_contain_no_private_keys(self):
        for path in MAIL.rglob("*"):
            if path.is_file():
                body = path.read_text(encoding="utf-8", errors="replace")
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertNotIn("PRIVATE KEY-----", body)
                    if path.suffix == ".template":
                        # Placeholders only; no generated token or key material.
                        self.assertNotRegex(body, r"[0-9a-f]{32,}")

    def test_mox_templates_are_tab_indented_and_safe(self):
        for name in ("mox.conf.template", "domains.conf.template"):
            body = (MAIL / "mox" / name).read_text(encoding="utf-8")
            with self.subTest(template=name):
                self.assertNotRegex(body, r"(?m)^ +\S", "sconf requires tabs")
        mox_conf = (MAIL / "mox/mox.conf.template").read_text(encoding="utf-8")
        internal = mox_conf.split("\tinternal:", 1)[1]
        self.assertIn("WebAPIHTTP:", internal)
        self.assertNotIn("WebAPIHTTP", mox_conf.split("\tinternal:", 1)[0])
        self.assertIn("- 127.0.0.1", internal)
        domains = (MAIL / "mox/domains.conf.template").read_text(encoding="utf-8")
        self.assertIn("Mode: testing", domains)
        self.assertIn("PathRegexp: ^/v1/send$", domains)
        self.assertIn("Authorization: Bearer {{WEBHOOK_TOKEN}}", domains)
        self.assertIn("FromIDLoginAddresses:", domains)


if __name__ == "__main__":
    unittest.main()
