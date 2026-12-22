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
         "WEBHOOK_TOKEN", "INCOMING_TOKEN", "CA_FILE", "IMAP_PORT"}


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
        # Google is not a mandatory probe target. An unconfigured probe must not authorize delivery.
        self.assertNotIn("gmail-smtp-in.l.google.com", src)
        self.assertIn("not_configured", src)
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
            expected = sorted(["relay-hmac-secret", "relay-hash-key", "mox-webhook-token",
                               "mox-webapi-password", "mox-mailbox-password", "mox-incoming-token",
                               "fiam-imap-password"])
            self.assertEqual(files, expected)
            self.assertEqual(stat.S_IMODE(sec.stat().st_mode), 0o700)
            seen = set()
            for p in sec.iterdir():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
                value = p.read_text().strip()
                self.assertGreaterEqual(len(value), 32)
                self.assertNotIn(value, r.stdout + r.stderr)
                seen.add(value)
            self.assertEqual(len(seen), 7, "secrets must be distinct")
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
            after = {p.name: p.read_bytes() for p in (h / "secrets").iterdir()}
            # Existing credentials preserved byte-for-byte. Only fiam-imap-password may be added.
            for name, data in before.items():
                self.assertEqual(after.get(name), data, f"existing secret mutated: {name}")
            self.assertIn("fiam-imap-password", after)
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




FAKE_ADB = r"""#!/bin/bash
# Fake adb: state in $FAKE_ADB_STATE. Logs calls with any pairing code masked.
S="$FAKE_ADB_STATE"
printf '%s\n' "$*" | sed -E 's/(pair [^ ]+ )[0-9]+/\1<CODE>/' | sed -E 's/([0-9]{1,3}\.){3}[0-9]{1,3}/<ip>/g' >> "$S/log"
case "${1:-}" in
  devices)
    echo "List of devices attached"
    [ -f "$S/connected" ] && printf 'localhost:37001\tdevice\n'
    exit 0 ;;
  mdns)
    echo "List of discovered mdns services"
    n=$(cat "$S/mdns_calls" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/mdns_calls"
    if [ -z "${FAKE_NO_PAIRING:-}" ] && { [ -z "${FAKE_PAIR_AFTER:-}" ] || [ "$n" -gt "$FAKE_PAIR_AFTER" ]; }; then
      printf 'adb-XXXX-abc\t_adb-tls-pairing._tcp\t10.0.0.5:41234\n'
    fi
    [ -n "${FAKE_NO_CONNECT_SVC:-}" ] || printf 'adb-XXXX-def\t_adb-tls-connect._tcp\t10.0.0.5:37001\n'
    exit 0 ;;
  pair)
    host="${2%:*}"; port="${2##*:}"
    # Optional port file: the pairing port currently shown by the popup.
    if [ -f "$S/pair_port" ] && [ "$port" != "$(cat "$S/pair_port")" ]; then
      echo "Failed: Wrong password or connection was dropped."; exit 1
    fi
    if [ "$host" = localhost ] && [ -n "${FAKE_LOCALHOST_PAIR_FAULT:-}" ]; then
      echo "error: protocol fault (couldn't read status message): Success"; exit 1
    fi
    if [ "${3:-}" = "${FAKE_GOOD_CODE:-123456}" ]; then
      echo "Successfully paired to $2 [guid=adb-XXXX]"; touch "$S/paired"; exit 0
    fi
    echo "Failed: Wrong password or connection was dropped."; exit 1 ;;
  connect)
    host="${2%:*}"
    if [ "$host" = localhost ] && [ -n "${FAKE_LOCALHOST_CONNECT_FAIL:-}" ]; then
      echo "failed to connect to $2"; exit 1
    fi
    if { [ -f "$S/paired" ] || [ -n "${FAKE_PREPAIRED:-}" ]; } && [ -z "${FAKE_CONNECT_FAIL:-}" ]; then
      touch "$S/connected"; echo "connected to $2"; exit 0
    fi
    echo "failed to connect to $2"; exit 1 ;;
  shell)
    shift
    case "$*" in
      "getprop ro.build.version.sdk") echo "${FAKE_SDK:-33}" ;;
      "/system/bin/device_config set_sync_disabled_for_tests persistent") echo persistent > "$S/sync" ;;
      "/system/bin/device_config set_sync_disabled_for_tests none") echo none > "$S/sync" ;;
      "/system/bin/device_config put activity_manager max_phantom_processes 2147483647")
        [ -n "${FAKE_APPLY_FAIL:-}" ] || echo 2147483647 > "$S/limit" ;;
      "/system/bin/device_config delete activity_manager max_phantom_processes") rm -f "$S/limit" ;;
      "/system/bin/device_config get activity_manager max_phantom_processes") cat "$S/limit" 2>/dev/null || echo null ;;
      "/system/bin/device_config get_sync_disabled_for_tests") cat "$S/sync" 2>/dev/null || echo none ;;
      "settings put global settings_enable_monitor_phantom_procs false") echo false > "$S/monitor" ;;
      "settings get global settings_enable_monitor_phantom_procs") cat "$S/monitor" 2>/dev/null || echo null ;;
      *) exit 1 ;;
    esac
    exit 0 ;;
esac
exit 1
"""

FAKE_AM = r"""#!/bin/bash
echo "$*" >> "$FAKE_ADB_STATE/am.log"
if [[ "$*" == *WirelessDebuggingActivity* ]] && [ -n "${FAKE_AM_NO_WIRELESS:-}" ]; then
  echo "Error: Activity class does not exist."; exit 1
fi
echo "Starting: Intent { act=android.intent.action.MAIN }"
"""

FAKE_DIALOG = r"""#!/bin/bash
echo "$*" >> "$FAKE_ADB_STATE/dialog.log"
[ -n "${FAKE_DIALOG_BROKEN:-}" ] && { echo "Termux:API app is not installed"; exit 1; }
# Lines in dialog_raw (one per dialog call) are printed verbatim when present:
# full JSON results, e.g. a cancel {"code":-2,"text":""}.
rf="$FAKE_ADB_STATE/dialog_raw"
if [ -s "$rf" ]; then
  head -n1 "$rf"; sed -i 1d "$rf"; exit 0
fi
f="$FAKE_ADB_STATE/dialog_answers"
if [ -s "$f" ]; then ans=$(head -n1 "$f"); sed -i 1d "$f"; else ans=""; fi
printf '{\n  "code": -1,\n  "text": "%s"\n}\n' "$ans"
"""


FAKE_IP = r"""#!/bin/bash
# Fake `ip`: reports a Wi-Fi IPv4 on wlan0 when FAKE_WLAN_IP is set.
if [ -n "${FAKE_WLAN_IP:-}" ] && [[ "$*" == *"wlan0"* ]]; then
  echo "12: wlan0    inet ${FAKE_WLAN_IP}/24 brd 10.0.0.255 scope global wlan0"
fi
exit 0
"""


class AndroidUnlock(unittest.TestCase):
    """aift-mail-termux-android-unlock.sh with stubbed adb / am / termux-dialog."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in (("adb", FAKE_ADB), ("am", FAKE_AM), ("termux-dialog", FAKE_DIALOG), ("ip", FAKE_IP)):
            p = self.bin / name
            p.write_text(body)
            p.chmod(0o755)
        # coreutils etc. without adb: link the tools the script uses.
        for tool in ("bash", "awk", "sed", "grep", "tr", "head", "sleep", "timeout", "cat", "rm", "mkdir", "touch"):
            src = shutil.which(tool)
            if src:
                (self.bin / tool).symlink_to(src)

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra):
        env = sandbox_env(str(self.root / "home"))
        sysdirs = [d for d in os.environ.get("PATH", "/usr/bin:/bin").split(":")
                   if d and not any((Path(d) / n).exists() for n in ("adb", "am", "termux-dialog", "termux-notification", "pkg"))]
        env["PATH"] = ":".join([str(self.bin), *sysdirs])
        env["FAKE_ADB_STATE"] = str(self.state)
        env.update({"AIFT_UNLOCK_POLL_INTERVAL": "0", "AIFT_UNLOCK_PAIR_POLL_SECS": "0",
                    "AIFT_UNLOCK_CONNECT_POLL_SECS": "0", "AIFT_UNLOCK_PRECHECK_POLL_SECS": "0"})
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def run_unlock(self, *args, stdin_tty=None, **extra):
        cmd = ["bash", str(TERMUX / "aift-mail-termux-android-unlock.sh"), *args]
        if stdin_tty is None:
            return subprocess.run(cmd, capture_output=True, text=True, env=self.env(**extra), stdin=subprocess.DEVNULL)
        # Give the script a pseudo-terminal so /dev/tty prompts work.
        import pty
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(cmd[0], cmd, self.env(**extra))
        os.write(fd, stdin_tty.encode())
        out = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        _, status = os.waitpid(pid, 0)
        return subprocess.CompletedProcess(cmd, os.waitstatus_to_exitcode(status), out.decode(errors="replace"), "")

    def adb_log(self):
        p = self.state / "log"
        return p.read_text() if p.exists() else ""

    def test_pair_success_detects_pairing_and_connect_ports_and_passes(self):
        r = self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_PAIR_AFTER=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("Found the pairing port automatically", out)
        self.assertIn("Paired (via localhost)", out)
        self.assertIn("PHANTOM LIMIT: PASS", out)
        log = self.adb_log()
        self.assertIn("pair localhost:41234 <CODE>", log)
        self.assertIn("connect localhost:37001", log)
        self.assertIn("device_config set_sync_disabled_for_tests persistent", log)
        self.assertIn("device_config put activity_manager max_phantom_processes 2147483647", log)
        self.assertIn("settings put global settings_enable_monitor_phantom_procs false", log)  # sdk 33 >= 32
        self.assertNotIn("123456", out)
        self.assertNotIn("10.0.0.5", out, "must not print the mDNS address")

    def test_android_12_does_not_touch_monitor_setting(self):
        r = self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_SDK=31)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("settings put global settings_enable_monitor_phantom_procs", self.adb_log())

    def test_android_14_mentions_dev_options_toggle(self):
        r = self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_SDK=34)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Disable child process restrictions", r.stdout)

    def test_wrong_code_retries_three_times_then_gives_up(self):
        (self.state / "dialog_answers").write_text("000000\n111111\n222222\n")
        r = self.run_unlock()
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pairing failed 3 times", out)
        self.assertEqual(self.adb_log().count("pair localhost:41234 <CODE>"), 3)
        for c in ("000000", "111111", "222222"):
            self.assertNotIn(c, out)
        self.assertNotIn("device_config put", self.adb_log())

    def test_dialog_popup_supplies_the_code_after_a_wrong_one(self):
        (self.state / "dialog_answers").write_text("000000\n123456\n")
        r = self.run_unlock()
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("PHANTOM LIMIT: PASS", out)
        dialog = (self.state / "dialog.log").read_text()
        self.assertIn("text -n -t ADB pairing code", dialog)

    def test_broken_dialog_falls_back_to_tty_prompt(self):
        r = self.run_unlock(stdin_tty="123456\n", FAKE_DIALOG_BROKEN=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("ADB pairing code", out)
        self.assertIn("PHANTOM LIMIT: PASS", out)

    def test_pairing_port_prompt_fallback_when_mdns_has_none(self):
        r = self.run_unlock("41234", "123456", FAKE_NO_PAIRING=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("pair localhost:41234 <CODE>", self.adb_log())

    def test_already_connected_skips_pairing(self):
        (self.state / "connected").touch()
        r = self.run_unlock()
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("pairing skipped", out)
        self.assertNotIn("pair ", self.adb_log())
        self.assertFalse((self.state / "am.log").exists(), "no need to open Settings")

    def test_previously_paired_connects_via_mdns_without_pairing(self):
        r = self.run_unlock(FAKE_PREPAIRED=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("pairing skipped", out)
        self.assertNotIn("pair ", self.adb_log())

    def test_verify_fail_when_setting_does_not_stick(self):
        r = self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_APPLY_FAIL=1)
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PHANTOM LIMIT: FAIL", out)

    def test_status_is_read_only(self):
        (self.state / "connected").touch()
        (self.state / "limit").write_text("2147483647\n")
        r = self.run_unlock("--status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("phantom limit: PASS (raised)", r.stdout)
        log = self.adb_log()
        self.assertNotRegex(log, r"put|delete|pair |connect | set_sync")

    def test_status_without_connection_is_unknown(self):
        r = self.run_unlock("--status")
        self.assertEqual(r.returncode, 0)
        self.assertIn("phantom limit: unknown - run android-unlock", r.stdout)

    def test_undo_restores_defaults(self):
        (self.state / "connected").touch()
        (self.state / "limit").write_text("2147483647\n")
        r = self.run_unlock("--undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("UNDO: PASS", r.stdout)
        log = self.adb_log()
        self.assertIn("device_config delete activity_manager max_phantom_processes", log)
        self.assertIn("device_config set_sync_disabled_for_tests none", log)
        self.assertFalse((self.state / "limit").exists())

    def test_undo_without_connection_changes_nothing(self):
        r = self.run_unlock("--undo", FAKE_NO_CONNECT_SVC=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotRegex(self.adb_log(), r"delete|set_sync")

    def test_opens_wireless_debugging_then_falls_back_to_developer_options(self):
        self.run_unlock(AIFT_ADB_PAIR_CODE="123456")
        am_log = (self.state / "am.log").read_text()
        self.assertIn("WirelessDebuggingActivity", am_log)
        self.assertNotIn("APPLICATION_DEVELOPMENT_SETTINGS", am_log)
        shutil.rmtree(self.state); self.state.mkdir()
        self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_AM_NO_WIRELESS=1)
        am_log = (self.state / "am.log").read_text()
        self.assertIn("APPLICATION_DEVELOPMENT_SETTINGS", am_log)

    def test_status_and_preflight_report_phantom_limit(self):
        for script in ("aift-mail-termux-status.sh",):
            r = subprocess.run(["bash", str(TERMUX / script)], capture_output=True, text=True, env=self.env())
            self.assertIn("phantom limit: unknown - run android-unlock", r.stdout + r.stderr)
        (self.state / "connected").touch()
        (self.state / "limit").write_text("2147483647\n")
        r = subprocess.run(["bash", str(TERMUX / "aift-mail-termux-status.sh")], capture_output=True, text=True, env=self.env())
        self.assertIn("phantom limit: raised", r.stdout)




    def test_parse_port_input_variants(self):
        import subprocess as sp
        funcs = self.root / "aift-mail-termux-android-unlock.sh"
        shutil.copy(TERMUX / "lib.sh", self.root / "lib.sh")
        src = (TERMUX / "aift-mail-termux-android-unlock.sh").read_text()
        funcs.write_text(src[:src.index("# -------")] + "\n")
        cases = {
            "41234": (0, "41234", "", ""),
            "10.0.0.7:41234": (0, "41234", "10.0.0.7", ""),
            "10.0.0.7:41234 587592": (0, "41234", "10.0.0.7", "587592"),
            "587592 10.0.0.7:41234": (0, "41234", "10.0.0.7", "587592"),
            "587592": (2, "", "", "587592"),
            "abc": (1, "", "", ""),
        }
        for text, (rc, port, ip, code) in cases.items():
            r = sp.run(["bash", "-c", '. "$1"; rc=0; parse_port_input "$2" || rc=$?; printf "%s|%s|%s|%s" "$rc" "$P_PORT" "$P_IP" "$P_CODE"',
                        "_", str(funcs), text], capture_output=True, text=True, env=self.env())
            self.assertEqual(r.stdout, f"{rc}|{port}|{ip}|{code}", f"input {text!r}: {r.stderr}")

    def test_code_typed_in_port_prompt_reasks_instead_of_exiting(self):
        (self.state / "dialog_answers").write_text("587592\n41234\n123456\n")
        r = self.run_unlock(FAKE_NO_PAIRING=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("that looks like the pairing code", out)
        self.assertIn("pair localhost:41234 <CODE>", self.adb_log())
        self.assertNotIn("587592", out)

    def test_ip_port_code_on_one_line_pairs_without_code_prompt(self):
        (self.state / "dialog_answers").write_text("10.0.0.7:41234 123456\n")
        r = self.run_unlock(FAKE_NO_PAIRING=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("pair localhost:41234 <CODE>", self.adb_log())
        self.assertNotIn("10.0.0.7", out)
        self.assertNotIn("123456", out)

    def test_failed_pair_reprompts_for_fresh_port_and_code(self):
        # Env has stale values from a closed popup (wrong code). After the failure the
        # script must ask again, not reuse them.
        (self.state / "dialog_answers").write_text("41235\n123456\n")
        r = self.run_unlock(AIFT_ADB_PAIR_PORT="41234", AIFT_ADB_PAIR_CODE="000000", FAKE_NO_PAIRING=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("Tap 'Pair device with pairing code' again", out)
        log = self.adb_log()
        self.assertIn("pair localhost:41234 <CODE>", log)
        self.assertIn("pair localhost:41235 <CODE>", log)
        self.assertNotIn("000000", out)

    def test_localhost_protocol_fault_falls_back_to_wifi_ip(self):
        r = self.run_unlock(AIFT_ADB_PAIR_CODE="123456", FAKE_LOCALHOST_PAIR_FAULT=1,
                            FAKE_WLAN_IP="10.0.0.9", FAKE_LOCALHOST_CONNECT_FAIL=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("protocol fault", out)
        self.assertIn("Paired (via the phone's Wi-Fi address)", out)
        log = self.adb_log()
        self.assertIn("pair localhost:41234 <CODE>", log)
        self.assertIn("pair <ip>:41234 <CODE>", log)
        self.assertIn("connect <ip>:37001", log)
        self.assertNotIn("10.0.0.9", out)
        self.assertNotIn("10.0.0.5", out)

    def _funcs(self):
        funcs = self.root / "funcs.sh"
        shutil.copy(TERMUX / "lib.sh", self.root / "lib.sh")
        src = (TERMUX / "aift-mail-termux-android-unlock.sh").read_text()
        funcs.write_text(src[:src.index("# -------")] + "\n")
        return funcs

    def _dialog_parse(self, raw, hide_node=False):
        env = self.env()
        if hide_node:
            nonode = self.root / "nonode"
            nonode.mkdir(exist_ok=True)
            for t in ("bash", "sed", "tr", "grep", "awk", "cat", "dirname"):
                if not (nonode / t).exists():
                    (nonode / t).symlink_to(shutil.which(t))
            env["PATH"] = str(nonode)
        r = subprocess.run(["bash", "-c", '. "$1"; rc=0; v="$(dialog_result_text "$2")" || rc=$?; printf "%s|%s" "$rc" "$v"',
                            "_", str(self._funcs()), raw], capture_output=True, text=True, env=env)
        return r.stdout

    def test_dialog_json_uses_top_level_text_and_detects_cancel(self):
        cases = {
            '{\n  "code": -1,\n  "text": "36599"\n}\n': "0|36599",
            # stale nested "text" inside "values" (a previous dialog's answer) is ignored
            '{"code":-1,"text":"36599","index":-1,"values":[{"index":0,"text":"587592"}]}': "0|36599",
            '{"values":[{"index":0,"text":"587592"}],"code":-1,"text":"36599"}': "0|36599",
            '{"code":-1,"text":"localhost:36599"}': "0|localhost:36599",
            '{"code":-2,"text":""}': "2|",
            '{"code":-2,"text":"36599"}': "2|",
            '{"code":-1,"text":""}': "2|",
            '{"code":-1,"values":[{"text":"587592"}]}': "2|",
            "Termux:API app is not installed": "1|",
            "": "1|",
        }
        for hide_node in (False, True):
            for raw, want in cases.items():
                self.assertEqual(self._dialog_parse(raw, hide_node), want,
                                 f"raw={raw!r} hide_node={hide_node}")

    def test_parse_port_input_accepts_36599_and_localhost(self):
        cases = {
            "36599": (0, "36599", "", ""),
            "localhost:36599": (0, "36599", "", ""),
            "10.0.0.7:36599": (0, "36599", "10.0.0.7", ""),
            "65535": (0, "65535", "", ""),
            "65536": (1, "", "", ""),
            "587592": (2, "", "", "587592"),
            "": (1, "", "", ""),
        }
        for text, (rc, port, ip, code) in cases.items():
            r = subprocess.run(["bash", "-c", '. "$1"; rc=0; parse_port_input "$2" || rc=$?; printf "%s|%s|%s|%s" "$rc" "$P_PORT" "$P_IP" "$P_CODE"',
                                "_", str(self._funcs()), text], capture_output=True, text=True, env=self.env())
            self.assertEqual(r.stdout, f"{rc}|{port}|{ip}|{code}", f"input {text!r}: {r.stderr}")

    def test_connect_prompt_dialog_json_with_stale_nested_code_connects_36599(self):
        # Phone case: pairing worked, mDNS has no connect service, the "ADB connect
        # port" pop-up result carries a stale nested "text" (the pairing code).
        (self.state / "dialog_raw").write_text(
            '{"code":-1,"text":"36599","index":-1,"values":[{"index":0,"text":"123456"}]}\n')
        r = self.run_unlock(AIFT_ADB_PAIR_PORT="41234", AIFT_ADB_PAIR_CODE="123456",
                            FAKE_NO_PAIRING=1, FAKE_NO_CONNECT_SVC=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("Paired (via localhost)", out)
        self.assertIn("connect localhost:36599", self.adb_log())
        self.assertNotIn("attempt", out.split("Paired (via localhost)")[1])
        self.assertNotIn("123456", out)

    def test_connect_prompt_cancelled_dialog_falls_back_to_tty(self):
        (self.state / "dialog_raw").write_text('{"code":-2,"text":""}\n')  # connect pop-up cancelled
        r = self.run_unlock(stdin_tty="36599\n", AIFT_ADB_PAIR_PORT="41234", AIFT_ADB_PAIR_CODE="123456",
                            FAKE_NO_PAIRING=1, FAKE_NO_CONNECT_SVC=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("connect localhost:36599", self.adb_log())
        self.assertNotIn("could not connect with that port", out)
        self.assertNotIn("looks like a pairing code; the connect port", out)

    def test_connect_prompt_empty_answers_do_not_spend_attempts(self):
        # Pop-up cancelled and nothing typed at the terminal, three times, then the
        # port: no "attempt n/3" lines, and it still connects.
        (self.state / "dialog_raw").write_text(
            '{"code":-2,"text":""}\n{"code":-2,"text":""}\n{"code":-1,"text":""}\n'
            '{"code":-1,"text":"36599"}\n')
        r = self.run_unlock(stdin_tty="\n\n\n", AIFT_ADB_PAIR_PORT="41234", AIFT_ADB_PAIR_CODE="123456",
                            FAKE_NO_PAIRING=1, FAKE_NO_CONNECT_SVC=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("no connect port was entered", out)
        self.assertNotIn("could not connect with that port", out)
        self.assertIn("connect localhost:36599", self.adb_log())


STUB_STEP = r"""#!/bin/bash
name="$(basename "$0" .sh)"
echo "stub $name $*" >> "$BOOT_LOG"
[ "${STUB_FAIL:-}" = "$name" ] && { echo "stub $name failed"; exit 1; }
if [ "$name" = aift-mail-termux-android-unlock ] && [ "${1:-}" = --status ]; then
  if [ -n "${STUB_ALREADY_RAISED:-}" ]; then echo "phantom limit: PASS (raised)"; else echo "phantom limit: not raised (default 32) - run android-unlock"; fi
fi
exit 0
"""


class Bootstrap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dir = self.root / "termux"
        self.dir.mkdir()
        shutil.copy(TERMUX / "lib.sh", self.dir / "lib.sh")
        shutil.copy(TERMUX / "aift-mail-termux-bootstrap.sh", self.dir / "aift-mail-termux-bootstrap.sh")
        for n in ("aift-mail-termux-android-unlock", "aift-mail-termux-install",
                  "aift-mail-termux-start", "aift-mail-termux-loopback-test", "aift-mail-termux-status"):
            p = self.dir / f"{n}.sh"
            p.write_text(STUB_STEP)
            p.chmod(0o755)
        self.log = self.root / "boot.log"

    def tearDown(self):
        self.tmp.cleanup()

    def run_boot(self, *args, **extra):
        env = sandbox_env(str(self.root / "home"))
        env["BOOT_LOG"] = str(self.log)
        env.update({k: str(v) for k, v in extra.items()})
        return subprocess.run(["bash", str(self.dir / "aift-mail-termux-bootstrap.sh"), "--skip-pull", *args],
                              capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)

    def steps(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_runs_all_steps_in_order_and_writes_log(self):
        r = self.run_boot()
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.steps(), [
            "stub aift-mail-termux-android-unlock --status",
            "stub aift-mail-termux-android-unlock ",
            "stub aift-mail-termux-install ",
            "stub aift-mail-termux-start loopback",
            "stub aift-mail-termux-loopback-test ",
            "stub aift-mail-termux-status ",
        ])
        self.assertIn("BOOTSTRAP: PASS", out)
        logs = list((self.root / "home/logs").glob("bootstrap-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertIn(str(logs[0]), out)
        self.assertIn("===== Bootstrap summary =====", logs[0].read_text())
        self.assertEqual(stat.S_IMODE(logs[0].stat().st_mode), 0o600)

    def test_skips_unlock_when_already_raised(self):
        r = self.run_boot(STUB_ALREADY_RAISED=1)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("android-unlock   SKIPPED (already raised)", out)
        self.assertNotIn("stub aift-mail-termux-android-unlock ", self.steps())

    def test_stops_at_first_failure(self):
        r = self.run_boot(STUB_FAIL="aift-mail-termux-start")
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('Stopped: "start loopback" failed', out)
        self.assertIn("start loopback   FAIL (exit 1)", out)
        self.assertIn("loopback-test    NOT RUN", out)
        self.assertIn("status           NOT RUN", out)
        self.assertNotIn("stub aift-mail-termux-loopback-test ", self.steps())
        self.assertIn("BOOTSTRAP: FAIL", out)

    def test_log_scrubs_ips_and_codes_but_keeps_loopback(self):
        env_script = self.dir / "aift-mail-termux-status.sh"
        env_script.write_text('#!/bin/bash\necho "peer 10.0.0.9 code 587592 local 127.0.0.1"\n')
        r = self.run_boot()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = next((self.root / "home/logs").glob("bootstrap-*.log")).read_text()
        self.assertNotIn("10.0.0.9", log)
        self.assertNotIn("587592", log)
        self.assertIn("127.0.0.1", log)


if __name__ == "__main__":
    unittest.main()
