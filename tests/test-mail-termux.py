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
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIFT_") and not k.startswith("FAKE_")}
    env["AIFT_MAIL_HOME"] = home
    return env


STUB_C = r"""
#include <stdio.h>
#include <string.h>
int main(int argc, char **argv) {
  if (argc > 1 && strcmp(argv[1], "version") == 0) { printf("v0.0.17\n"); return 0; }
  fprintf(stderr, "stub mox: unsupported command\n"); return 1;
}
"""

FAKE_UNAME = r"""#!/bin/sh
case "${1:-}" in
  -o) echo "${FAKE_UNAME_O:-GNU/Linux}" ;;
  -m) echo "${FAKE_UNAME_M:-aarch64}" ;;
  *) exec /usr/bin/uname "$@" ;;
esac
"""

# Stands in for the Go compiler: records its arguments/environment and "builds" by
# copying a prepared file into the GOPATH layout go uses for cross-compiled binaries.
FAKE_GO = r"""#!/bin/bash
{ echo "args: $*"; echo "GOOS=$GOOS GOARCH=$GOARCH CGO_ENABLED=$CGO_ENABLED GOFLAGS=$GOFLAGS GOBIN=${GOBIN-<unset>} GOSUMDB=${GOSUMDB-<default>} GOPROXY=${GOPROXY-<default>}"; } >> "$FAKE_GO_LOG"
if [ "${1:-}" = version ]; then echo "go version go1.27.4 android/arm64"; exit 0; fi
if [ "${1:-}" = install ]; then
  [ -n "${FAKE_GO_FAIL:-}" ] && { echo "go: simulated build failure" >&2; exit 1; }
  mkdir -p "$GOPATH/bin/${GOOS}_${GOARCH}"
  cp "$FAKE_GO_OUT" "$GOPATH/bin/${GOOS}_${GOARCH}/mox"
  exit 0
fi
exit 0
"""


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




@unittest.skipUnless(shutil.which("gcc"), "gcc not installed")
class AndroidSourceBuild(unittest.TestCase):
    """Android refuses the official linux/arm64 Mox (static non-PIE ET_EXEC):
    'has unexpected e_type: 2'. On Android the installer builds Mox from source."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="aift-android-")
        cls.fb = Path(cls.tmp) / "fakebin"
        cls.fb.mkdir()
        for name, body in (("uname", FAKE_UNAME), ("go", FAKE_GO)):
            (cls.fb / name).write_text(body)
            (cls.fb / name).chmod(0o755)
        src = Path(cls.tmp) / "stub.c"
        src.write_text(STUB_C)
        cls.pie = Path(cls.tmp) / "stub-pie"
        cls.nopie = Path(cls.tmp) / "stub-nopie"
        subprocess.run(["gcc", "-static-pie", "-o", str(cls.pie), str(src)], check=True)
        subprocess.run(["gcc", "-static", "-o", str(cls.nopie), str(src)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self, home, **extra):
        e = sandbox_env(home)
        e["PATH"] = f"{self.fb}:{e['PATH']}"
        e["FAKE_UNAME_O"] = "Android"
        e["FAKE_GO_LOG"] = str(Path(self.tmp) / "go.log")
        e["FAKE_GO_OUT"] = str(self.pie)
        e.update(extra)
        return e

    def install(self, home, **extra):
        return subprocess.run(["bash", str(TERMUX / "aift-mail-termux-install.sh"), "--skip-pkg"],
                              capture_output=True, text=True, env=self.env(home, **extra))

    def elf(self, path):
        out = subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; elf_type "{path}"'], capture_output=True, text=True)
        return out.stdout.strip()

    def test_elf_type_helper_distinguishes_pie_from_non_pie(self):
        self.assertEqual(self.elf(self.pie), "DYN")
        self.assertEqual(self.elf(self.nopie), "EXEC")
        txt = Path(self.tmp) / "plain.txt"
        txt.write_text("hello")
        self.assertEqual(self.elf(txt), "NOT_ELF")

    def test_android_detected_by_prefix_without_uname_o(self):
        out = subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; is_android && echo yes || echo no'],
                             capture_output=True, text=True,
                             env={**os.environ, "PATH": f"{self.fb}:{os.environ['PATH']}", "FAKE_UNAME_O": "GNU/Linux",
                                  "PREFIX": "/data/data/com.termux/files/usr"})
        self.assertEqual(out.stdout.strip(), "yes")

    def test_replaces_bad_non_pie_binary_and_keeps_secrets(self):
        with tempfile.TemporaryDirectory() as home:
            h = Path(home)
            (h / "bin").mkdir()
            shutil.copy(self.nopie, h / "bin/mox")
            (h / "secrets").mkdir()
            for n in ("relay-hmac-secret", "relay-hash-key", "mox-webhook-token", "mox-webapi-password",
                      "mox-mailbox-password", "mox-incoming-token"):
                (h / "secrets" / n).write_text(f"keep-{n}-" + "x" * 32)
                (h / "secrets" / n).chmod(0o600)
            before = {p.name: p.read_bytes() for p in (h / "secrets").iterdir()}
            log = Path(self.tmp) / "go.log"
            log.write_text("")
            r = self.install(home)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Android/Termux detected", r.stdout)
            self.assertIn("Replacing the existing Mox binary (ELF type EXEC", r.stdout)
            self.assertIn("Built binary ELF type: DYN", r.stdout)
            self.assertIn("Mox runs: v0.0.17", r.stdout)
            self.assertEqual(self.elf(h / "bin/mox"), "DYN")
            self.assertEqual({p.name: p.read_bytes() for p in (h / "secrets").iterdir()}, before)
            golog = log.read_text()
            self.assertIn("install -buildmode=pie github.com/mjl-/mox@v0.0.17", golog)
            self.assertIn("GOOS=android GOARCH=arm64 CGO_ENABLED=0 GOFLAGS=-trimpath", golog)
            self.assertIn("GOBIN=<unset>", golog)
            self.assertIn("GOSUMDB=<default>", golog)
            self.assertIn("GOPROXY=<default>", golog)
            self.assertEqual(list((h / "bin").glob("gobuild.*")), [])

    def test_rerun_keeps_a_good_binary_without_rebuilding(self):
        with tempfile.TemporaryDirectory() as home:
            h = Path(home)
            (h / "bin").mkdir()
            shutil.copy(self.pie, h / "bin/mox")
            log = Path(self.tmp) / "go.log"
            log.write_text("")
            r = self.install(home)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("already installed, PIE, and running", r.stdout)
            self.assertNotIn("args: install", log.read_text())

    def test_refuses_build_that_is_not_pie(self):
        with tempfile.TemporaryDirectory() as home:
            r = self.install(home, FAKE_GO_OUT=str(self.nopie))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("not DYN (PIE)", r.stderr)
            self.assertFalse((Path(home) / "bin/mox").exists())

    def test_refuses_build_that_does_not_report_the_pinned_version(self):
        with tempfile.TemporaryDirectory() as home:
            src = Path(self.tmp) / "wrong.c"
            src.write_text(STUB_C.replace("v0.0.17", "v0.0.16"))
            wrong = Path(self.tmp) / "stub-wrong"
            subprocess.run(["gcc", "-static-pie", "-o", str(wrong), str(src)], check=True)
            r = self.install(home, FAKE_GO_OUT=str(wrong))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("did not report v0.0.17", r.stderr)
            self.assertFalse((Path(home) / "bin/mox").exists())

    def test_build_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as home:
            r = self.install(home, FAKE_GO_FAIL="1")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("building Mox from source failed", r.stderr)

    def test_non_arm64_android_is_refused(self):
        with tempfile.TemporaryDirectory() as home:
            r = self.install(home, FAKE_UNAME_M="x86_64")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("aarch64", r.stderr)

    def test_non_android_linux_still_uses_pinned_checksum_download(self):
        with tempfile.TemporaryDirectory() as home:
            fake = Path(home) / "fake-mox"
            fake.write_bytes(os.urandom(128))
            env = self.env(home, FAKE_UNAME_O="GNU/Linux")
            r = subprocess.run(["bash", str(TERMUX / "aift-mail-termux-install.sh"), "--skip-pkg", "--from-file", str(fake)],
                               capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("SHA-256 MISMATCH", r.stderr)


class StartShowsMoxError(unittest.TestCase):
    def test_initonly_failure_prints_mox_output(self):
        if node_major() < 22:
            self.skipTest("Node 22+ required")
        with tempfile.TemporaryDirectory() as home:
            fake = Path(home) / "fakemox"
            fake.write_text('#!/bin/sh\necho "linker: unexpected e_type: 2 (simulated)" >&2\nexit 1\n')
            fake.chmod(0o755)
            env = sandbox_env(str(Path(home) / "h"))
            env["AIFT_MOX_BIN"] = str(fake)
            r = subprocess.run(["bash", str(TERMUX / "aift-mail-termux-start.sh"), "loopback"],
                               capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("unexpected e_type: 2 (simulated)", r.stderr)
            self.assertIn("mox localserve -initonly failed", r.stderr)


class GoBuildCleanup(unittest.TestCase):
    def test_readonly_module_cache_is_removed_quietly(self):
        with tempfile.TemporaryDirectory() as home:
            h = Path(home)
            stale = h / "bin/gobuild.stale"
            (stale / "pkg/mod/example.com/x@v1").mkdir(parents=True)
            f = stale / "pkg/mod/example.com/x@v1/a.go"
            f.write_text("package x\n")
            for d in (stale / "pkg/mod/example.com/x@v1", stale / "pkg/mod/example.com"):
                d.chmod(0o555)
            other = h / "bin/keepme"
            other.mkdir()
            r = subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; cleanup_stale_gobuild_dirs'],
                               capture_output=True, text=True, env=sandbox_env(home))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("Permission denied", r.stdout + r.stderr)
            self.assertFalse(stale.exists())
            self.assertTrue(other.exists(), "must not touch non-gobuild folders")

    def test_remove_refuses_paths_outside_gobuild_pattern(self):
        with tempfile.TemporaryDirectory() as home:
            victim = Path(home) / "bin/mox-data"
            victim.mkdir(parents=True)
            subprocess.run(["bash", "-c", f'. "{TERMUX}/lib.sh"; remove_gobuild_dir "{victim}"'],
                           capture_output=True, env=sandbox_env(home))
            self.assertTrue(victim.exists())


class NoBroadKills(unittest.TestCase):
    def test_no_pkill_killall_or_group_kills(self):
        for p in list(TERMUX.glob("*.sh")) + list(TERMUX.glob("*.mjs")):
            text = p.read_text(encoding="utf-8")
            with self.subTest(file=p.name):
                self.assertNotRegex(text, r"\b(pkill|killall)\b")
                self.assertNotRegex(text, r"\bkill\s+(-\w+\s+)?(0|-1)\b")
                self.assertNotRegex(text, r"process\.kill\(")


class StatusLiveness(unittest.TestCase):
    def status(self, home):
        return subprocess.run(["bash", str(TERMUX / "aift-mail-termux-status.sh")],
                              capture_output=True, text=True, env=sandbox_env(home)).stdout

    def test_reports_dead_alive_and_reused_pids(self):
        with tempfile.TemporaryDirectory() as home:
            run = Path(home) / "run"
            run.mkdir(parents=True)
            (run / "mox.pid").write_text("999999")
            sleeper = subprocess.Popen(["sleep", "30"])
            try:
                (run / "relay.pid").write_text(str(sleeper.pid))
                out = self.status(home)
                self.assertIn("mox:      DEAD", out)
                self.assertIn("another program", out)
            finally:
                sleeper.kill()
                sleeper.wait()


if __name__ == "__main__":
    unittest.main()
