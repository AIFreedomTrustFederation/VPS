"""Static + sandboxed tests for ops/mail/termux. Never touches the network, DNS, or real secrets;
every run uses a throw-away AIFT_MAIL_HOME."""
from pathlib import Path
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TERMUX = ROOT / "ops/mail/termux"
SCRIPTS = sorted(TERMUX.glob("*.sh"))
TEMPLATES = sorted((TERMUX / "mox").glob("*.template"))
KNOWN = {"UID", "SMTP_PORT", "HTTP_PORT", "METRICS_PORT", "RELAY_PORT", "SINK_PORT",
         "WEBHOOK_TOKEN", "INCOMING_TOKEN", "CA_FILE"}


def node_major():
    try:
        return int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"], text=True).strip())
    except Exception:
        return 0


def sandbox_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIFT_")}
    env["AIFT_MAIL_HOME"] = home
    return env


class ScriptContract(unittest.TestCase):
    def test_scripts_exist_and_follow_repo_conventions(self):
        names = {p.name for p in SCRIPTS}
        for expected in ("aift-mail-termux-install.sh", "aift-mail-termux-start.sh", "aift-mail-termux-stop.sh",
                         "aift-mail-termux-preflight.sh", "aift-mail-termux-status.sh",
                         "aift-mail-termux-killswitch.sh", "aift-mail-termux-loopback-test.sh", "lib.sh"):
            self.assertIn(expected, names)
        for p in SCRIPTS:
            text = p.read_text(encoding="utf-8")
            with self.subTest(script=p.name):
                if p.name != "lib.sh":
                    self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
                    self.assertIn("set -Eeuo pipefail", text)
                self.assertEqual(subprocess.run(["bash", "-n", str(p)], capture_output=True).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck_clean(self):
        r = subprocess.run(["shellcheck", "-S", "style", "-x", *map(str, SCRIPTS)], capture_output=True, text=True, cwd=TERMUX)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_no_unverified_binaries_or_pipe_to_shell(self):
        for p in SCRIPTS:
            text = p.read_text(encoding="utf-8")
            with self.subTest(script=p.name):
                self.assertNotRegex(text, r"curl[^\n|]*\|\s*(ba|z)?sh")
                self.assertNotRegex(text, r"\bwget\b[^\n]*\|\s*(ba|z)?sh")
                self.assertNotIn("--insecure", text)
                self.assertNotRegex(text, r"curl[^\n]*\s-k\s")
                self.assertNotIn("sudo", text)
                self.assertNotRegex(text, r"\bsu\s+-")

    def test_mox_release_is_pinned_with_sha256(self):
        env = (TERMUX / "mox-release.env").read_text(encoding="utf-8")
        self.assertRegex(env, r'MOX_SHA256_LINUX_ARM64="?[0-9a-f]{64}"?')
        self.assertRegex(env, r'MOX_URL="?https://')
        self.assertNotIn("latest", env)
        self.assertRegex(env, r"MOX_VERSION=\"?v\d+\.\d+\.\d+")
        install = (TERMUX / "aift-mail-termux-install.sh").read_text(encoding="utf-8")
        self.assertIn("sha256sum", install)
        self.assertIn("Refusing to install", install)

    def test_only_unprivileged_ports(self):
        lib = (TERMUX / "lib.sh").read_text(encoding="utf-8")
        for name in ("AIFT_RELAY_PORT", "AIFT_MOX_HTTP_PORT", "AIFT_MOX_METRICS_PORT", "AIFT_MOX_SMTP_PORT", "AIFT_INCOMING_SINK_PORT"):
            m = re.search(rf"{name}=\"\$\{{{name}:-(\d+)\}}\"", lib)
            self.assertIsNotNone(m, name)
            self.assertGreaterEqual(int(m.group(1)), 1024, name)
        for t in TEMPLATES:
            self.assertNotRegex(t.read_text(encoding="utf-8"), r"(?m)^\s*(Address|Port):\s*(?:[0-9]|[1-9][0-9]{1,2}|10[01][0-9]|102[0-3])\s*$")

    def test_loopback_binds_127_0_0_1_only(self):
        t = (TERMUX / "mox/mox.loopback.conf.template").read_text(encoding="utf-8")
        for line in re.findall(r"IPs:[^\n]*\n(?:\t+- [^\n]*\n)+", t):
            for ip in re.findall(r"- ([^\s#]+)", line):
                self.assertEqual(ip, "127.0.0.1", line)
        self.assertNotIn("0.0.0.0", t)
        self.assertNotIn("::", t.replace("::1", ""))

    def test_templates_use_only_known_placeholders_and_no_inline_secrets(self):
        for t in TEMPLATES:
            text = t.read_text(encoding="utf-8")
            with self.subTest(template=t.name):
                # Mox's sconf format requires TAB indentation, never spaces.
                self.assertEqual([l for l in text.splitlines() if l.startswith(" ")], [])
                self.assertLessEqual(set(re.findall(r"\{\{([A-Z_]+)\}\}", text)), KNOWN)
                self.assertNotRegex(text, r"(?i)password:\s*\S{8,}")

    def test_scripts_never_print_secret_values(self):
        for name in ("aift-mail-termux-start.sh", "aift-mail-termux-install.sh", "aift-mail-termux-status.sh", "lib.sh"):
            text = (TERMUX / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertNotRegex(text, r"(echo|printf|say)[^\n]*(\$\(\s*secret\b|secret_path)")
                self.assertNotRegex(text, r"(echo|printf|say)[^\n]*\$\{?(HMAC|WEBHOOK|PASSWORD|TOKEN)")

    def test_preflight_never_writes_smtp_commands_other_than_quit(self):
        src = (TERMUX / "preflight.mjs").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\bsock\.write\(([^)]*)\)", src), ["'QUIT\\r\\n'"])
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("//"))
        self.assertIsNone(re.search(r"(?i)MAIL FROM|RCPT TO|\bDATA\b\\r|HELO|EHLO|AUTH ", code))
        self.assertIn("gmail-smtp-in.l.google.com", src)
        sh = (TERMUX / "aift-mail-termux-preflight.sh").read_text(encoding="utf-8")
        self.assertNotRegex(sh, r"(?i)sendmail|swaks|mail -s")


class SandboxedRuns(unittest.TestCase):
    def test_tampered_binary_is_refused_and_not_installed(self):
        if node_major() < 22:
            self.skipTest("Node 22+ required")
        with tempfile.TemporaryDirectory() as home:
            fake = Path(home) / "fake-mox"
            fake.write_bytes(os.urandom(256))
            r = subprocess.run(["bash", str(TERMUX / "aift-mail-termux-install.sh"), "--skip-pkg", "--from-file", str(fake)],
                               capture_output=True, text=True, env=sandbox_env(home))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("SHA-256 MISMATCH", r.stderr)
            self.assertFalse((Path(home) / "bin/mox").exists())
            self.assertEqual([p.name for p in (Path(home) / "bin").iterdir()], [])

    def test_secret_files_are_0600_in_0700_dirs_and_never_printed(self):
        with tempfile.TemporaryDirectory() as home:
            env = sandbox_env(home)
            r = subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; ensure_secrets; ensure_secrets'],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            sec = Path(home) / "secrets"
            files = sorted(p.name for p in sec.iterdir())
            self.assertEqual(files, sorted(["relay-hmac-secret", "relay-hash-key", "mox-webhook-token",
                                            "mox-webapi-password", "mox-mailbox-password", "mox-incoming-token"]))
            self.assertEqual(stat.S_IMODE(sec.stat().st_mode), 0o700)
            seen = set()
            for p in sec.iterdir():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
                value = p.read_text().strip()
                self.assertGreaterEqual(len(value), 32)
                self.assertNotIn(value, r.stdout + r.stderr)
                seen.add(value)
            self.assertEqual(len(seen), 6, "secrets must be distinct")
            # Second run must not rotate or loosen anything.
            os.chmod(sec / "relay-hmac-secret", 0o644)
            before = (sec / "relay-hmac-secret").read_text()
            subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; ensure_secrets'], capture_output=True, env=env)
            self.assertEqual((sec / "relay-hmac-secret").read_text(), before)
            self.assertEqual(stat.S_IMODE((sec / "relay-hmac-secret").stat().st_mode), 0o600)

    def test_live_mode_refuses_without_a_fresh_deliverable_preflight(self):
        if node_major() < 22:
            self.skipTest("Node 22+ required")
        fake_mox = shutil.which("true") or "/bin/true"
        with tempfile.TemporaryDirectory() as home:
            env = sandbox_env(home)
            env["AIFT_MOX_BIN"] = fake_mox
            start = str(TERMUX / "aift-mail-termux-start.sh")
            r = subprocess.run(["bash", start, "live"], capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("preflight", r.stderr)
            (Path(home) / "preflight.json").write_text('{"verdict":"DEV/TEST NODE ONLY","checkedAt":"2999-01-01T00:00:00Z"}')
            r = subprocess.run(["bash", start, "live"], capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("live mode refused", r.stderr)
            self.assertFalse((Path(home) / "run/mox.pid").exists())

    def test_unknown_start_mode_is_rejected(self):
        with tempfile.TemporaryDirectory() as home:
            r = subprocess.run(["bash", str(TERMUX / "aift-mail-termux-start.sh"), "bogus"], capture_output=True, text=True, env=sandbox_env(home))
            self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
