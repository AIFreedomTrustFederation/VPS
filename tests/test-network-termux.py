"""Tests for ops/network/termux. Static checks always run; sandboxed checks use a stub
ipfs; the real two-daemon selftest runs only when a real Kubo `ipfs` is on PATH and the
user is not root. Never touches the network beyond loopback, or any real node state."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops/network/termux/aift-network-termux.sh"
START = ROOT / "ops/network/start.sh"

STUB_IPFS = r"""#!/bin/sh
# Stub Kubo: records calls, keeps repo layout, never networks.
echo "IPFS_PATH=$IPFS_PATH PNET=$LIBP2P_FORCE_PNET $*" >> "$STUB_LOG"
case "$1" in
  version) echo "0.43.2"; exit 0 ;;
  init) echo '{}' > "$IPFS_PATH/config"; exit 0 ;;
  config) exit 0 ;;
esac
exit 1
"""

PEER = "12D3KooWPWXw55zuVizbZ2e8rSYrMATfbKBEoj4Ds6wGqrEmALuo"


def run(args, env, check=False):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True,
                          capture_output=True, check=check, timeout=120)


class Static(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text()

    def test_syntax(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)

    def test_mirrors_private_network_config(self):
        for line in ("AutoConf.Enabled false", "Bootstrap '[]'", "Routing.Type '\"none\"'",
                     "Discovery.MDNS.Enabled false", "Swarm.DisableNatPortMap true",
                     "Addresses.Gateway '[]'", "Gateway.NoFetch true"):
            self.assertIn(line, self.text)
            self.assertIn(line.split()[0], START.read_text())
        self.assertIn('Addresses.API "/ip4/127.0.0.1/tcp/$api_port"', self.text)
        self.assertIn("LIBP2P_FORCE_PNET=1", self.text)
        self.assertIn("Swarm.RelayClient.Enabled false", self.text)
        self.assertIn("Swarm.RelayService.Enabled false", self.text)

    def test_key_never_echoed(self):
        # The key hex only goes into files opened with noclobber; no line prints it to the terminal.
        for line in self.text.splitlines():
            if "swarm.key" in line or "$hex" in line or "$key" in line:
                self.assertNotRegex(line, r"say .*\$(hex|key)\b")
        self.assertNotIn("cat \"$(key_file", self.text)
        self.assertEqual(self.text.count("set -o noclobber"), 3)

    def test_pkg_never_reads_the_terminal(self):
        # A pasted block must not be swallowed by apt: every pkg install goes through pkg_install.
        self.assertIn('pkg_install() { pkg install -y "$@" </dev/null; }', self.text)
        calls = [l for l in self.text.splitlines() if re.search(r"\bpkg install\b", l)]
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("pkg_install kubo termux-services", self.text)

    def test_setup_and_versions(self):
        self.assertIn('setup) cmd_setup "$@" ;;', self.text)
        self.assertIn('KUBO_SUPPORTED="${AIFT_KUBO_SUPPORTED:-0.42.0 0.43.2}"', self.text)
        readme = (ROOT / "ops/network/termux/README.md").read_text()
        self.assertIn("aift-network-termux.sh setup", readme)
        self.assertIn("pkg install -y git </dev/null", readme)

    def test_no_release_secrets(self):
        lowered = self.text.lower()
        for word in ("cloudflare_api_token", "cf_api_token", "signing_key", "wrangler"):
            self.assertNotIn(word, lowered)


@unittest.skipIf(os.geteuid() == 0, "script refuses root")
class Sandboxed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aift-net-termux-test-")
        bindir = Path(self.tmp, "bin"); bindir.mkdir()
        stub = bindir / "ipfs"; stub.write_text(STUB_IPFS); stub.chmod(0o755)
        self.env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(Path(self.tmp, "home")),
                    "TMPDIR": self.tmp, "STUB_LOG": str(Path(self.tmp, "ipfs.log")),
                    "NODE_NAME": "test-node"}
        Path(self.env["HOME"]).mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def invite(self, **over):
        lines = {"network": None, "node": "node-a",
                 "peer": f"/ip4/192.168.1.20/tcp/4001/p2p/{PEER}", "key": "ab" * 32}
        lines.update(over)
        p = Path(self.tmp, "invite.txt")
        p.write_text("".join(f"{k}={v}\n" for k, v in lines.items() if v is not None))
        p.chmod(0o600)
        return p

    def test_init_creates_private_key_not_printed(self):
        r = run(["init"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        key = Path(self.env["HOME"], ".aift-test-node/network/ipfs/swarm.key")
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        hexkey = key.read_text().splitlines()[2]
        self.assertRegex(hexkey, r"^[0-9a-f]{64}$")
        self.assertNotIn(hexkey, r.stdout + r.stderr)
        log = Path(self.env["STUB_LOG"]).read_text()
        repo_calls = [l for l in log.splitlines() if not l.rstrip().endswith(("version", "version --number"))]
        self.assertTrue(repo_calls)
        self.assertTrue(all("PNET=1" in l and "/network/ipfs" in l for l in repo_calls))
        # Second init keeps the same key.
        run(["init"], self.env, check=True)
        self.assertEqual(key.read_text().splitlines()[2], hexkey)

    def test_join_valid_invite(self):
        r = run(["join", str(self.invite())], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("ab" * 32, r.stdout + r.stderr)
        approved = Path(self.env["HOME"], ".aift-test-node/network/approved-peers").read_text()
        self.assertEqual(approved.strip(), f"/ip4/192.168.1.20/tcp/4001/p2p/{PEER}")
        self.assertIn(f'Peering.Peers [{{"ID":"{PEER}","Addrs":["/ip4/192.168.1.20/tcp/4001"]}}]',
                      Path(self.env["STUB_LOG"]).read_text())

    def test_join_rejects_bad_invites(self):
        bad = [
            {"peer": "/ip4/1.2.3.4/tcp/1/p2p/x;rm -rf ~"},
            {"peer": f"/dns4/evil.example/tcp/4001/p2p/{PEER}"},
            {"peer": f"/ip4/999.1.1.1/tcp/4001/p2p/{PEER}"},
            {"peer": f"/ip4/1.2.3.4./tcp/4001/p2p/{PEER}"},
            {"key": "zz" * 32},
            {"key": None},
            {"peer": None},
            {"network": "0000000000000000"},
            {"extra": "1"},
        ]
        for over in bad:
            with self.subTest(over=over):
                r = run(["join", str(self.invite(**over))], self.env)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse(Path(self.env["HOME"], ".aift-test-node/network/ipfs/config").exists())

    def test_join_accepts_crlf_invite(self):
        p = self.invite()
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
        r = run(["join", str(p)], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stale_pid_file_is_not_trusted(self):
        run(["init"], self.env, check=True)
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            run_dir = Path(self.env["HOME"], ".aift-test-node/network/run")
            run_dir.mkdir(mode=0o700, exist_ok=True)
            (run_dir / "daemon.pid").write_text(f"{sleeper.pid}\n")
            r = run(["stop"], self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIsNone(sleeper.poll(), "stop killed an unrelated process")
            self.assertFalse((run_dir / "daemon.pid").exists())
        finally:
            sleeper.kill(); sleeper.wait()

    def test_join_refuses_other_network(self):
        run(["init"], self.env, check=True)
        r = run(["join", str(self.invite())], self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("different network", r.stderr)

    def test_rejects_bad_settings(self):
        for k, v in (("NODE_NAME", "../x"), ("AIFT_NETWORK_SWARM_PORT", "80"),
                     ("AIFT_NETWORK_STORAGE_MAX", "lots")):
            with self.subTest(k=k):
                env = dict(self.env, **{k: v})
                self.assertNotEqual(run(["init"], env).returncode, 0)


@unittest.skipUnless(shutil.which("ipfs") and os.geteuid() != 0, "needs real Kubo ipfs and a non-root user")
class RealKubo(unittest.TestCase):
    def test_selftest(self):
        tmp = tempfile.mkdtemp(prefix="aift-net-termux-real-")
        try:
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "NODE_NAME": "selftest"}
            r = run(["selftest"], env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("PASS:", r.stdout)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [])
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
