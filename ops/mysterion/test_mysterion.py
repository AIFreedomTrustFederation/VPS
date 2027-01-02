#!/usr/bin/env python3
"""Tests for Mysterion's Google-free host tooling (host check, Incus plan, launcher)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import host_check  # noqa: E402
import incus_plan  # noqa: E402

GIB = 1024 ** 3


def deps(**over):
    base = dict(
        system=lambda: "Linux",
        env={"HOME": "/home/zz-secret-home", "USER": "zzsecretuser"},
        uid=lambda: 1000,
        user=lambda: "zzsecretuser",
        which=lambda t: f"/usr/bin/{t}" if t in {"curl", "python3", "systemctl", "loginctl"} else None,
        run=lambda argv: (0, "yes") if argv[0] == "loginctl" else (0, ""),
        mem_total=lambda: 8 * GIB,
        disk_free=lambda p: 50 * GIB,
        port_state=lambda port: "free",
    )
    base.update(over)
    return host_check.Deps(**base)


def status(result, name):
    return next(c["status"] for c in result["checks"] if c["name"] == name)


class HostCheckTest(unittest.TestCase):
    def test_ready_host(self):
        r = host_check.check(deps())
        self.assertTrue(r["ready"], r)
        self.assertFalse(r["google_cloud_required"])

    def test_output_names_no_user_or_path(self):
        text = json.dumps(host_check.check(deps()))
        self.assertNotIn("zzsecretuser", text)
        self.assertNotIn("zz-secret-home", text)

    def test_root_fails(self):
        r = host_check.check(deps(uid=lambda: 0))
        self.assertFalse(r["ready"])
        self.assertEqual(status(r, "non-root"), "fail")

    def test_termux_fails(self):
        r = host_check.check(deps(env={"HOME": "/x", "PREFIX": "/data/data/com.termux/files/usr"}))
        self.assertEqual(status(r, "linux"), "fail")
        self.assertFalse(r["ready"])

    def test_no_systemd_user_session_fails(self):
        r = host_check.check(deps(run=lambda argv: (1, "") if argv[0] == "systemctl" else (0, "yes")))
        self.assertEqual(status(r, "systemd-user"), "fail")

    def test_linger_off_fails(self):
        r = host_check.check(deps(run=lambda argv: (0, "no") if argv[0] == "loginctl" else (0, "")))
        self.assertEqual(status(r, "linger"), "fail")

    def test_missing_curl_fails(self):
        r = host_check.check(deps(which=lambda t: None if t == "curl" else f"/usr/bin/{t}"))
        self.assertEqual(status(r, "tool:curl"), "fail")

    def test_low_memory_and_disk_fail(self):
        r = host_check.check(deps(mem_total=lambda: 1 * GIB, disk_free=lambda p: 2 * GIB))
        self.assertEqual(status(r, "memory"), "fail")
        self.assertEqual(status(r, "disk"), "fail")

    def test_port_in_use_needs_operator_confirmation(self):
        busy = dict(port_state=lambda port: "in-use")
        # A hermes binary on PATH does not prove who owns the listener.
        with_hermes = deps(which=lambda t: f"/usr/bin/{t}", **busy)
        self.assertEqual(status(host_check.check(with_hermes), "webapp-port"), "fail")
        r = host_check.check(deps(**busy), port_in_use_is_hermes=True)
        self.assertEqual(status(r, "webapp-port"), "warn")
        self.assertTrue(r["ready"])

    def test_port_unknown_is_not_free(self):
        r = host_check.check(deps(port_state=lambda port: "unknown"), port_in_use_is_hermes=True)
        self.assertEqual(status(r, "webapp-port"), "fail")

    def test_real_port_probe_distinguishes_refused_and_listening(self):
        import socket as _s
        srv = _s.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertEqual(host_check._port_state(port), "in-use")
        finally:
            srv.close()
        self.assertEqual(host_check._port_state(port), "free")


KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExampleExample mysterion"


class IncusPlanTest(unittest.TestCase):
    def test_default_plan_is_deterministic_and_closed(self):
        a = incus_plan.build_plan()
        self.assertEqual(a, incus_plan.build_plan())
        self.assertEqual(a["published_ports"], [])
        devices = a["profile"]["devices"]
        self.assertEqual({d["type"] for d in devices.values()}, {"disk", "nic"})
        self.assertNotIn("proxy", json.dumps(devices))
        cfg = a["profile"]["config"]
        self.assertEqual(cfg["security.privileged"], "false")
        self.assertEqual(cfg["security.nesting"], "false")
        self.assertFalse(a["google_cloud_required"])

    def test_cloud_init_creates_locked_user_with_linger(self):
        ud = incus_plan.build_plan(public_key=KEY)["profile"]["config"]["cloud-init.user-data"]
        self.assertTrue(ud.startswith("#cloud-config\n"))
        body = json.loads(ud.split("\n", 1)[1])
        self.assertEqual(body["runcmd"], [["loginctl", "enable-linger", "mysterion"]])
        self.assertTrue(body["users"][0]["lock_passwd"])
        self.assertEqual(body["users"][0]["ssh_authorized_keys"], [KEY])
        self.assertFalse(body["ssh_pwauth"])
        self.assertIn("dbus-user-session", body["packages"])

    def test_vm_flag(self):
        p = incus_plan.build_plan(vm=True)
        self.assertIn("--vm", p["commands"][2]["argv"])
        self.assertNotIn("security.privileged", p["profile"]["config"])

    def test_rejects_bad_inputs(self):
        bad = [dict(name="Bad_Name"), dict(name="a;rm"), dict(user="root"), dict(user="Bad"),
               dict(image="ubuntu:24.04"), dict(image="images:debian/12"), dict(cpu=0),
               dict(memory="1GiB"), dict(memory="4G"), dict(disk="5GiB"), dict(network="bad net")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(incus_plan.PlanError):
                incus_plan.build_plan(**kw)

    def test_public_key_file_rules(self):
        with tempfile.TemporaryDirectory() as d:
            good = Path(d, "k.pub"); good.write_text(KEY + "\n")
            self.assertEqual(incus_plan.read_public_key(str(good)), KEY)
            priv = Path(d, "k"); priv.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
            with self.assertRaises(incus_plan.PlanError):
                incus_plan.read_public_key(str(priv))
            two = Path(d, "two.pub"); two.write_text(KEY + "\n" + KEY + "\n")
            with self.assertRaises(incus_plan.PlanError):
                incus_plan.read_public_key(str(two))

    def _runner(self, existing_instance=False, existing_profile=False, linger="yes", fail_on=None):
        calls = []

        def runner(argv, input=None):  # noqa: A002
            calls.append((argv, input))
            rc, out = 0, ""
            if argv[1] == "info":
                rc = 0 if existing_instance else 1
            elif argv[1:3] == ["profile", "show"]:
                rc = 0 if existing_profile else 1
            elif "loginctl" in argv:
                out = linger + "\n"
            if fail_on and fail_on in argv:
                rc = 1
            return SimpleNamespace(returncode=rc, stdout=out, stderr="boom")
        return runner, calls

    def test_apply_runs_steps_in_order(self):
        runner, calls = self._runner()
        log = incus_plan.apply(incus_plan.build_plan(), runner)
        verbs = [c[0][1:3] for c in calls]
        self.assertEqual([v[0] for v in verbs], ["info", "profile", "profile", "profile", "launch", "exec", "exec", "exec"])
        self.assertEqual(calls[2][0][1:4], ["profile", "create", "aift-mysterion-mysterion"])
        edit = next(c for c in calls if c[0][1:3] == ["profile", "edit"])
        self.assertEqual(json.loads(edit[1])["devices"]["root"]["size"], "20GiB")
        self.assertTrue(all("returncode" in s or "skipped" in s for s in log))

    def test_apply_never_touches_existing_instance(self):
        runner, calls = self._runner(existing_instance=True)
        with self.assertRaises(incus_plan.PlanError):
            incus_plan.apply(incus_plan.build_plan(), runner)
        self.assertEqual(len(calls), 1)

    def test_apply_refuses_existing_profile_without_editing_it(self):
        runner, calls = self._runner(existing_profile=True)
        with self.assertRaises(incus_plan.PlanError):
            incus_plan.apply(incus_plan.build_plan(), runner)
        self.assertEqual([c[0][1] for c in calls], ["info", "profile"])
        self.assertFalse(any(c[0][1:3] == ["profile", "edit"] for c in calls))

    def test_profile_is_per_instance(self):
        a, b = incus_plan.build_plan(name="one"), incus_plan.build_plan(name="two")
        self.assertNotEqual(a["profile_name"], b["profile_name"])
        self.assertIn("aift-mysterion-two", b["commands"][2]["argv"])

    def test_cloud_init_warning_exit_is_accepted(self):
        base, calls = self._runner()

        def runner(argv, input=None):  # noqa: A002
            if "cloud-init" in argv:
                calls.append((argv, input))
                return SimpleNamespace(returncode=2, stdout="", stderr="deprecated key")
            return base(argv, input)
        incus_plan.apply(incus_plan.build_plan(), runner)
        self.assertTrue(any(c[0][-1] == "--value" for c in calls))

    def test_vm_agent_wait_retries(self):
        state = {"n": 0}
        base, calls = self._runner()

        def runner(argv, input=None):  # noqa: A002
            if argv[-1] == "true" and argv[1] == "exec":
                state["n"] += 1
                calls.append((argv, input))
                return SimpleNamespace(returncode=0 if state["n"] >= 3 else 1, stdout="", stderr="agent")
            return base(argv, input)
        sleeps = []
        incus_plan.apply(incus_plan.build_plan(vm=True), runner, sleep=sleeps.append)
        self.assertEqual(state["n"], 3)
        self.assertEqual(len(sleeps), 2)

    def test_apply_stops_on_failure_and_on_missing_linger(self):
        runner, calls = self._runner(fail_on="launch")
        with self.assertRaises(incus_plan.PlanError):
            incus_plan.apply(incus_plan.build_plan(), runner)
        self.assertFalse(any("cloud-init" in c[0] for c in calls))
        runner, _ = self._runner(linger="no")
        with self.assertRaises(incus_plan.PlanError):
            incus_plan.apply(incus_plan.build_plan(), runner)

    def test_no_delete_or_stop_anywhere(self):
        argvs = [s["argv"] for s in incus_plan.build_plan(vm=True)["commands"]]
        for argv in argvs:
            self.assertFalse({"delete", "stop", "rm", "config", "publish", "copy", "move"} & set(argv[1:2]), argv)
        # The only profile edit is on the plan's own new profile.
        edits = [a for a in argvs if a[1:3] == ["profile", "edit"]]
        self.assertEqual(edits, [["incus", "profile", "edit", "aift-mysterion-mysterion"]])

    def test_cli_dry_run_prints_plan(self):
        p = subprocess.run([sys.executable, "-B", str(HERE / "incus_plan.py")],
                           capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["schema"], incus_plan.SCHEMA)
        p = subprocess.run([sys.executable, "-B", str(HERE / "incus_plan.py"), "--user", "root"],
                           capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, 2)


# Fakes that act like a remote host rooted at AIFT_FAKE_ROOT, so the staged
# copy, the on-target digest check and the real-uid check really run.
FAKE_INCUS = r"""#!/usr/bin/env bash
printf '%s\0' incus "$@" >> "$AIFT_TEST_LOG"; printf '\n' >> "$AIFT_TEST_LOG"
root="$AIFT_FAKE_ROOT"
remote() { HOME="$root/home/mysterion" PATH="$AIFT_FAKE_REMOTE_BIN:$PATH" bash -c "$1"; }
[[ "$1" == exec ]] || exit 1
while [[ "$1" != -- ]]; do shift; done; shift
case "$1" in
  getent) echo "mysterion:x:1001:1002::/home/mysterion:/bin/bash" ;;
  runuser)
    if [[ "$2" == -l ]]; then remote "$5"; exit $?; fi
    shift 4  # runuser -u USER --
    args=(); for a in "$@"; do [[ "$a" == /home/* ]] && a="$root$a"; args+=("$a"); done
    PATH="$AIFT_FAKE_REMOTE_BIN:$PATH" "${args[@]}"; rc=$?
    if [[ $rc == 0 && -n "${AIFT_TEST_CORRUPT:-}" && "${args[0]}" == sh ]]; then echo tampered >> "${args[-1]}"; fi
    exit $rc ;;
  *) exit 1 ;;
esac
"""

FAKE_SSH = r"""#!/usr/bin/env bash
printf '%s\0' ssh "$@" >> "$AIFT_TEST_LOG"; printf '\n' >> "$AIFT_TEST_LOG"
HOME="$AIFT_FAKE_ROOT/home/mysterion" PATH="$AIFT_FAKE_REMOTE_BIN:$PATH" bash -c "${@: -1}"
"""

FAKE_SCP = r"""#!/usr/bin/env bash
printf '%s\0' scp "$@" >> "$AIFT_TEST_LOG"; printf '\n' >> "$AIFT_TEST_LOG"
src="${@: -2:1}"; dst="${@: -1}"; home="$AIFT_FAKE_ROOT/home/mysterion"
if [[ "$dst" == *:* ]]; then
  out="$home/${dst#*:}"; [[ -d "$(dirname "$out")" ]] || exit 1
  cp -- "$src" "$out"; [[ -z "${AIFT_TEST_CORRUPT:-}" ]] || echo tampered >> "$out"
else
  in="$home/${src#*:}"; [[ -f "$in" ]] || exit 1; cp -- "$in" "$dst"
fi
"""

FAKE_ID = r"""#!/usr/bin/env bash
case "$1" in -u|-ru) echo "${AIFT_TEST_UID:-1001}" ;; -un) echo "${AIFT_TEST_UNAME:-mysterion}" ;; *) exit 1 ;; esac
"""

GENESIS = """#!/usr/bin/env bash
echo run >> "$HOME/runs.log"
[ "$AIFT_ON_VM" = 1 ] || exit 9
mkdir -p "$HOME/AIFT-reports"
echo ok > "$HOME/AIFT-reports/AIFT-MYSTERION-GENESIS-$AIFT_RUN_ID.txt"
"""

RUN_ID = "20261230T000000Z-42"


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.bin = t / "bin"; self.bin.mkdir()
        self.rbin = t / "rbin"; self.rbin.mkdir()
        for d, name, body in ((self.bin, "incus", FAKE_INCUS), (self.bin, "ssh", FAKE_SSH),
                              (self.bin, "scp", FAKE_SCP), (self.rbin, "id", FAKE_ID)):
            f = d / name; f.write_text(body); f.chmod(0o755)
        self.root = t / "remote"
        self.home = self.root / "home" / "mysterion"; self.home.mkdir(parents=True)
        self.log = t / "calls.log"
        self.script = t / "genesis.sh"; self.script.write_text(GENESIS)
        self.digest = hashlib.sha256(self.script.read_bytes()).hexdigest()
        self.reports = t / "reports"

    def tearDown(self):
        self.tmp.cleanup()

    def launch(self, *args, **extra):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", AIFT_TEST_LOG=str(self.log),
                   HOME=self.tmp.name, AIFT_FAKE_ROOT=str(self.root), AIFT_FAKE_REMOTE_BIN=str(self.rbin),
                   AIFT_LAUNCH_RUN_ID=RUN_ID)
        env.update(extra)
        return subprocess.run(["bash", str(HERE / "launch.sh"), *args], capture_output=True,
                              text=True, env=env, check=False)

    def go(self, target, **extra):
        return self.launch("--target", target, "--script", str(self.script), "--sha256", self.digest,
                           "--report-dir", str(self.reports), **extra)

    def calls(self):
        if not self.log.exists():
            return []
        return [ln.strip("\0").split("\0") for ln in self.log.read_text().split("\n") if ln.strip("\0")]

    def runs(self):
        f = self.home / "runs.log"
        return f.read_text().count("run") if f.exists() else 0

    def stage(self):
        return self.home / ".aift-mysterion-stage" / RUN_ID

    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(HERE / "launch.sh")]).returncode, 0)

    def test_valid_copy_runs_once_and_cleans_up(self):
        for target in ("incus:mysterion", "ssh:mysterion@node1.example"):
            with self.subTest(target=target):
                self.tearDown(); self.setUp()
                p = self.go(target)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.runs(), 1)
                report = self.reports / f"AIFT-MYSTERION-GENESIS-{RUN_ID}.txt"
                self.assertEqual(report.read_text(), "ok\n")
                self.assertFalse(self.stage().exists())
                self.assertEqual(oct((self.home / ".aift-mysterion-stage").stat().st_mode & 0o777), "0o700")
                self.assertNotIn("gcloud", self.log.read_text())

    def test_incus_copies_run_as_the_account_not_root(self):
        self.assertEqual(self.go("incus:mysterion").returncode, 0)
        calls = self.calls()
        self.assertFalse(any(c[1:2] == ["file"] for c in calls), "incus file push/pull runs as root")
        copies = [c for c in calls if "runuser" in c and "-u" in c]
        self.assertEqual(len(copies), 2)
        self.assertEqual(copies[0][-1], f"/home/mysterion/.aift-mysterion-stage/{RUN_ID}/genesis.sh")
        self.assertEqual(copies[1][-1], f"/home/mysterion/AIFT-reports/AIFT-MYSTERION-GENESIS-{RUN_ID}.txt")
        self.assertTrue(all(c[c.index("-u") + 1] == "mysterion" for c in copies))

    def test_script_exit_94_is_not_reported_as_refusal(self):
        self.script.write_text("#!/usr/bin/env bash\necho run >> \"$HOME/runs.log\"\nexit 94\n")
        self.digest = hashlib.sha256(self.script.read_bytes()).hexdigest()
        p = self.go("ssh:mysterion@node1.example")
        self.assertEqual(p.returncode, 95, p.stderr)
        self.assertEqual(self.runs(), 1)

    def test_unreachable_target_is_not_called_a_refusal(self):
        (self.bin / "ssh").write_text("#!/usr/bin/env bash\nexit 255\n")
        p = self.go("ssh:mysterion@node1.example")
        self.assertEqual(p.returncode, 5, p.stderr)
        self.assertIn("could not reach", p.stderr)

    def test_failed_copy_cleans_only_its_stage(self):
        (self.bin / "scp").write_text("#!/usr/bin/env bash\nexit 1\n")
        p = self.go("ssh:mysterion@node1.example")
        self.assertEqual(p.returncode, 5, p.stderr)
        self.assertFalse(self.stage().exists())
        self.assertTrue((self.home / ".aift-mysterion-stage").is_dir())
        self.assertEqual(self.runs(), 0)

    def test_corrupt_transfer_is_refused_on_target(self):
        for target in ("incus:mysterion", "ssh:mysterion@node1.example"):
            with self.subTest(target=target):
                self.tearDown(); self.setUp()
                p = self.go(target, AIFT_TEST_CORRUPT="1")
                self.assertEqual(p.returncode, 4, p.stderr)
                self.assertIn("does not match the reviewed digest", p.stderr)
                self.assertEqual(self.runs(), 0)
                self.assertFalse(self.stage().exists())

    def test_preexisting_stage_is_refused_and_left_alone(self):
        for target in ("incus:mysterion", "ssh:mysterion@node1.example"):
            with self.subTest(target=target):
                self.tearDown(); self.setUp()
                self.stage().mkdir(parents=True)
                marker = self.stage() / "keep"; marker.write_text("x")
                p = self.go(target)
                self.assertEqual(p.returncode, 4, p.stderr)
                self.assertIn("already exists", p.stderr)
                self.assertTrue(marker.exists())
                self.assertEqual(self.runs(), 0)
                self.assertFalse(any(c[0] == "scp" or ("runuser" in c and "-u" in c) for c in self.calls()))

    def test_symlinked_stage_parent_is_refused(self):
        for target in ("incus:mysterion", "ssh:mysterion@node1.example"):
            with self.subTest(target=target):
                self.tearDown(); self.setUp()
                elsewhere = Path(self.tmp.name) / "elsewhere"; elsewhere.mkdir()
                (self.home / ".aift-mysterion-stage").symlink_to(elsewhere)
                p = self.go(target)
                self.assertEqual(p.returncode, 4, p.stderr)
                self.assertIn("staging parent is a symlink", p.stderr)
                self.assertEqual(list(elsewhere.iterdir()), [])
                self.assertEqual(self.runs(), 0)

    def test_alias_resolving_to_root_or_wrong_account_is_refused(self):
        for extra, msg in (({"AIFT_TEST_UID": "0"}, "is root"), ({"AIFT_TEST_UNAME": "someone"}, "is not mysterion")):
            for target in ("ssh:mysterion-host", "incus:mysterion"):
                with self.subTest(target=target, extra=extra):
                    self.tearDown(); self.setUp()
                    p = self.go(target, **extra)
                    self.assertEqual(p.returncode, 4, p.stderr)
                    self.assertIn(msg, p.stderr)
                    self.assertEqual(self.runs(), 0)
                    self.assertFalse(any(c[0] == "scp" or ("runuser" in c and "-u" in c) for c in self.calls()))

    def test_local_digest_mismatch_copies_nothing(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script), "--sha256", "0" * 64)
        self.assertEqual(p.returncode, 2)
        self.assertIn("does not match", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_rejects_bad_targets_and_inputs(self):
        for target in ("gcloud:vm", "incus:Bad;x", "ssh:root@host", "ssh:a b", "ssh:-oProxyCommand=x"):
            with self.subTest(target=target):
                p = self.launch("--target", target, "--script", str(self.script), "--sha256", self.digest)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn("BLOCKED:", p.stderr)
        p = self.launch("--target", "incus:m", "--script", str(self.script), "--sha256", self.digest,
                        "--user", "root")
        self.assertIn("not root", p.stderr)
        p = self.launch("--script", str(self.script), "--target")
        self.assertIn("--target needs a value", p.stderr)
        p = self.launch("stray", "--target", "incus:m")
        self.assertIn("unknown argument", p.stderr)
        p = self.go("incus:mysterion", AIFT_LAUNCH_RUN_ID="../x")
        self.assertIn("run id is invalid", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_report_exits_3(self):
        self.script.write_text("#!/usr/bin/env bash\necho run >> \"$HOME/runs.log\"\n")
        self.digest = hashlib.sha256(self.script.read_bytes()).hexdigest()
        for target in ("incus:mysterion", "ssh:host_alias"):
            with self.subTest(target=target):
                p = self.go(target)
                self.assertEqual(p.returncode, 3, p.stderr)

    def test_script_failure_passes_through(self):
        self.script.write_text("#!/usr/bin/env bash\nexit 7\n")
        self.digest = hashlib.sha256(self.script.read_bytes()).hexdigest()
        p = self.go("ssh:mysterion@node1.example")
        self.assertEqual(p.returncode, 7, p.stderr)
        self.assertFalse(self.stage().exists())

    def test_dry_run_calls_nothing(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script),
                        "--sha256", self.digest, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("runuser -u mysterion", p.stderr)
        self.assertIn("does not match the reviewed digest", p.stdout)
        self.assertEqual(self.calls(), [])



# --- Termux phone scripts (ops/mysterion/termux) -----------------------------

import io
import shutil
import tarfile

TX = HERE / "termux"
TX_SCRIPTS = ["setup.sh", "start.sh", "stop.sh", "status.sh", "sync.sh", "boot.sh"]
PINNED_COMMIT = "2973acab88a1580343b65a9811748f0c3e14840f"


def fake_termux(tmp: Path, arch: str = "aarch64") -> dict:
    """Environment that looks like Termux, with a fake uname for the architecture."""
    bindir = tmp / "fakebin"
    bindir.mkdir(exist_ok=True)
    uname = bindir / "uname"
    uname.write_text(f'#!/bin/sh\nif [ "$1" = "-m" ]; then echo {arch}; else echo Linux; fi\n')
    uname.chmod(0o755)
    # The scripts refuse root; tests may run as root, so the fake Termux user is uid 1000.
    fake_id = bindir / "id"
    fake_id.write_text('#!/bin/sh\nif [ "$1" = "-u" ]; then echo 1000; else exec /usr/bin/id "$@"; fi\n')
    fake_id.chmod(0o755)
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "PREFIX": "/data/data/com.termux/files/usr",
        "TERMUX_VERSION": "0.118",
        "AIFT_MYST_TERMUX_PREFIX": "/data/data/com.termux/files/usr",
        "PATH": f"{bindir}:{env.get('PATH', '')}",
    })
    return env


def run_tx(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(TX / script), *args], env=env, capture_output=True, text=True, timeout=60)


class TermuxScriptsTest(unittest.TestCase):
    def test_files_exist(self):
        for name in TX_SCRIPTS + ["lib.sh", "pins.env", "restore_backup.py", "configure_webapp.py"]:
            self.assertTrue((TX / name).is_file(), name)

    def test_bash_syntax(self):
        for name in TX_SCRIPTS + ["lib.sh"]:
            self.assertEqual(subprocess.run(["bash", "-n", str(TX / name)]).returncode, 0, name)

    def test_shellcheck_clean(self):
        if shutil.which("shellcheck") is None:
            self.skipTest("shellcheck not installed")
        p = subprocess.run(["shellcheck", "-x", "-S", "warning", *[str(TX / n) for n in TX_SCRIPTS],
                            str(TX / "lib.sh")], capture_output=True, text=True, cwd=TX)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_refuses_outside_termux(self):
        env = dict(os.environ)
        env.pop("TERMUX_VERSION", None)
        env.pop("PREFIX", None)
        for name in TX_SCRIPTS + ["status.sh"]:
            p = run_tx(name, env=env)
            self.assertEqual(p.returncode, 2, (name, p.stdout, p.stderr))
            self.assertIn("inside Termux", p.stderr, name)

    def test_refuses_non_aarch64(self):
        with tempfile.TemporaryDirectory() as d:
            env = fake_termux(Path(d), arch="x86_64")
            for name in ["setup.sh", "start.sh", "status.sh", "sync.sh"]:
                p = run_tx(name, env=env)
                self.assertEqual(p.returncode, 2, (name, p.stderr))
                self.assertIn("aarch64", p.stderr, name)

    def test_refuses_renamed_termux_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            env = fake_termux(Path(d))
            env["PREFIX"] = "/data/data/com.termux.other/files/usr"
            p = run_tx("status.sh", env=env)
            self.assertEqual(p.returncode, 2, p.stderr)

    def test_status_in_fake_termux_reports_without_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            env = fake_termux(Path(d))
            p = run_tx("status.sh", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("role: primary", p.stdout)
            self.assertIn("tunnel token file: missing", p.stdout)

    def test_bad_role_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            env = fake_termux(Path(d))
            role = Path(env["HOME"]) / ".aift-mysterion" / "role"
            role.parent.mkdir(parents=True)
            role.write_text("both\n")
            p = run_tx("status.sh", env=env)
            self.assertEqual(p.returncode, 2)
            p = run_tx("setup.sh", "--role", "leader", env=env)
            self.assertEqual(p.returncode, 2)

    def test_standby_does_not_sync(self):
        with tempfile.TemporaryDirectory() as d:
            env = fake_termux(Path(d))
            role = Path(env["HOME"]) / ".aift-mysterion" / "role"
            role.parent.mkdir(parents=True)
            role.write_text("standby\n")
            p = run_tx("sync.sh", env=env)
            self.assertEqual(p.returncode, 2)
            self.assertIn("primary", p.stderr)

    def _primary(self, d):
        env = fake_termux(Path(d))
        run = Path(env["HOME"]) / ".aift-mysterion" / "run"
        run.mkdir(parents=True)
        (run.parent / "role").write_text("primary\n")
        return env, run

    def test_boot_keeps_a_hand_stopped_primary_stopped(self):
        with tempfile.TemporaryDirectory() as d:
            env, run = self._primary(d)
            (run / "stop").touch()
            p = run_tx("boot.sh", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("stopped by hand", p.stdout)
            self.assertFalse((run / "supervisor.pid").exists())

    def test_boot_never_starts_a_standby(self):
        with tempfile.TemporaryDirectory() as d:
            env, run = self._primary(d)
            (run.parent / "role").write_text("standby\n")
            p = run_tx("boot.sh", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("standby", p.stdout)
            self.assertFalse((run / "supervisor.pid").exists())

    def test_second_start_is_refused_while_one_is_in_progress(self):
        with tempfile.TemporaryDirectory() as d:
            env, run = self._primary(d)
            (run / "start.lock").mkdir()
            p = run_tx("start.sh", env=env)
            self.assertEqual(p.returncode, 2)
            self.assertIn("another start is in progress", p.stderr)
            self.assertFalse((run / "supervisor.pid").exists())

    def test_backup_leaves_secret_looking_files_out(self):
        with tempfile.TemporaryDirectory() as d:
            env, run = self._primary(d)
            home = Path(env["HOME"])
            prof = home / ".hermes/profiles/mysterion"
            (prof / "memories").mkdir(parents=True)
            (prof / "memories/MEMORY.md").write_text("m")
            (prof / "skills/x").mkdir(parents=True)
            (prof / "skills/x/SKILL.md").write_text("s")
            (prof / "skills/x/.env").write_text("K=v")
            (prof / "skills/x/api.key").write_text("k")
            (home / "AIFT-workspace/mysterion").mkdir(parents=True)
            (home / "AIFT-workspace/mysterion/cf.token").write_text("t")
            (home / "AIFT-workspace/mysterion/token").write_text("t")
            (home / "AIFT-workspace/mysterion/.envrc").write_text("t")
            p = run_tx("sync.sh", "--local", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            with tarfile.open(run.parent / "backups/mysterion-state.tgz") as t:
                names = t.getnames()
            self.assertIn(".hermes/profiles/mysterion/memories/MEMORY.md", names)
            self.assertIn(".hermes/profiles/mysterion/skills/x/SKILL.md", names)
            for bad in (".env", "api.key", "cf.token", "/token", ".envrc"):
                self.assertFalse(any(n.endswith(bad) for n in names), bad)

    def test_hermes_is_pinned(self):
        pins = (TX / "pins.env").read_text()
        self.assertIn(f'HERMES_COMMIT="{PINNED_COMMIT}"', pins)
        self.assertIn('HERMES_TAG="v1.1.3"', pins)
        self.assertRegex(pins, r'WEBAPP_LAYER_DIGEST="sha256:[0-9a-f]{64}"')
        setup = (TX / "setup.sh").read_text()
        self.assertIn("checkout -q --detach \"$HERMES_COMMIT\"", setup)
        self.assertNotRegex(setup, r"checkout[^\n]*\b(main|master)\b")
        self.assertNotIn("pkg install hermes-agent", setup)

    def test_no_secret_literals(self):
        blob = "\n".join(p.read_text() for p in sorted(TX.iterdir()) if p.is_file())
        # Cloudflare tunnel tokens are base64 JSON starting with eyJ; also catch common key shapes.
        self.assertNotRegex(blob, r"eyJ[A-Za-z0-9_-]{20,}")
        self.assertNotRegex(blob, r"(?i)(api[_-]?key|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{12,}")
        self.assertNotRegex(blob, r"gh[pousr]_[A-Za-z0-9]{20,}")
        self.assertNotRegex(blob, r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
        start = (TX / "start.sh").read_text()
        self.assertIn("--token-file \"$MYST_TOKEN_FILE\"", start)
        self.assertNotRegex(start, r"--token\s+[^f]")

    def test_tunnel_token_never_printed(self):
        for name in TX_SCRIPTS + ["lib.sh"]:
            text = (TX / name).read_text()
            self.assertNotRegex(text, r"(cat|echo|printf)[^\n]*\$MYST_TOKEN_FILE\"?\s*$", name)

    def test_no_workflow_or_cloudflare_changes_needed(self):
        blob = "\n".join(p.read_text() for p in sorted(TX.iterdir()) if p.is_file())
        self.assertNotIn("api.cloudflare.com", blob)
        self.assertNotIn("gcloud", blob)


def make_backup(path: Path, extra: dict[str, bytes] | None = None, link: bool = False, traversal: bool = False):
    with tarfile.open(path, "w:gz") as t:
        files = {
            ".hermes/profiles/mysterion/SOUL.md": b"soul",
            ".hermes/profiles/mysterion/memories/MEMORY.md": b"memory",
            ".hermes/profiles/mysterion/skills/aift/x/SKILL.md": b"skill",
            "AIFT-workspace/mysterion/notes.txt": b"notes",
            ".hermes/profiles/mysterion/.env": b"KEY=not-a-real-secret",
            ".hermes/auth.json": b"{}",
        }
        files.update(extra or {})
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        if link:
            ti = tarfile.TarInfo(".hermes/profiles/mysterion/skills/link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            t.addfile(ti)
        if traversal:
            ti = tarfile.TarInfo("../escape")
            ti.size = 1
            t.addfile(ti, io.BytesIO(b"x"))


class TermuxRestoreTest(unittest.TestCase):
    def restore(self, backup: Path, home: Path, *extra: str):
        return subprocess.run([sys.executable, "-B", str(TX / "restore_backup.py"), "--backup", str(backup),
                               "--home", str(home), *extra], capture_output=True, text=True)

    def test_restores_only_non_secret_state(self):
        with tempfile.TemporaryDirectory() as d:
            b, home = Path(d) / "b.tgz", Path(d) / "home"
            home.mkdir()
            make_backup(b)
            p = self.restore(b, home)
            self.assertEqual(p.returncode, 0, p.stderr)
            prof = home / ".hermes/profiles/mysterion"
            self.assertEqual((prof / "SOUL.md").read_text(), "soul")
            self.assertTrue((prof / "memories/MEMORY.md").is_file())
            self.assertTrue((prof / "skills/aift/x/SKILL.md").is_file())
            self.assertTrue((home / "AIFT-workspace/mysterion/notes.txt").is_file())
            self.assertFalse((prof / ".env").exists())
            self.assertFalse((home / ".hermes/auth.json").exists())
            self.assertEqual((prof / "SOUL.md").stat().st_mode & 0o777, 0o600)

    def test_fresh_profile_is_restored_in_place_and_keeps_settings(self):
        # "hermes profile create" seeds config.yaml, SOUL.md and skills; the restore must still apply.
        with tempfile.TemporaryDirectory() as d:
            b, home = Path(d) / "b.tgz", Path(d) / "home"
            prof = home / ".hermes/profiles/mysterion"
            (prof / "skills/seed").mkdir(parents=True)
            (prof / "SOUL.md").write_text("seeded")
            (prof / "config.yaml").write_text("model: mine\n")
            (prof / ".env").write_text("KEY=phone-own\n")
            make_backup(b)
            p = self.restore(b, home)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((prof / "SOUL.md").read_text(), "soul")
            self.assertTrue((prof / "memories/MEMORY.md").is_file())
            self.assertEqual((prof / "config.yaml").read_text(), "model: mine\n")
            self.assertEqual((prof / ".env").read_text(), "KEY=phone-own\n")
            aside = home / ".aift-mysterion/before-restore"
            self.assertTrue(any(aside.rglob("SOUL.md")))
            self.assertEqual(sorted(p.name for p in prof.parent.iterdir()), ["mysterion"])

    def test_profile_with_memories_needs_force_and_keeps_keys(self):
        with tempfile.TemporaryDirectory() as d:
            b, home = Path(d) / "b.tgz", Path(d) / "home"
            prof = home / ".hermes/profiles/mysterion"
            (prof / "memories").mkdir(parents=True)
            (prof / "memories/MEMORY.md").write_text("newer")
            (prof / "auth.json").write_text("{}")
            make_backup(b)
            self.assertEqual(self.restore(b, home).returncode, 0)
            self.assertEqual((prof / "memories/MEMORY.md").read_text(), "newer")
            self.assertEqual(self.restore(b, home, "--force").returncode, 0)
            self.assertNotEqual((prof / "memories/MEMORY.md").read_text(), "newer")
            self.assertTrue((prof / "auth.json").is_file())
            moved = list((home / ".aift-mysterion/before-restore").rglob("MEMORY.md"))
            self.assertEqual([m.read_text() for m in moved], ["newer"])
            # Nothing that Hermes could count as a second agent.
            self.assertEqual(sorted(p.name for p in prof.parent.iterdir()), ["mysterion"])

    def test_two_forced_restores_in_a_row_keep_every_previous_copy(self):
        with tempfile.TemporaryDirectory() as d:
            b, home = Path(d) / "b.tgz", Path(d) / "home"
            prof = home / ".hermes/profiles/mysterion"
            (prof / "memories").mkdir(parents=True)
            (prof / "memories/MEMORY.md").write_text("original")
            (prof / "SOUL.md").write_text("original-soul")
            make_backup(b)
            for _ in range(2):
                self.assertEqual(self.restore(b, home, "--force").returncode, 0)
            aside = home / ".aift-mysterion/before-restore"
            self.assertEqual(len(list(aside.iterdir())), 2)
            souls = sorted(p.read_text() for p in aside.rglob("SOUL.md"))
            self.assertIn("original-soul", souls)
            self.assertFalse(any(aside.rglob("memories/memories")))

    def test_link_in_a_parent_refuses_before_changing_anything(self):
        with tempfile.TemporaryDirectory() as d:
            b, home = Path(d) / "b.tgz", Path(d) / "home"
            prof = home / ".hermes/profiles/mysterion"
            prof.mkdir(parents=True)
            (prof / "SOUL.md").write_text("keep")
            elsewhere = Path(d) / "elsewhere"; elsewhere.mkdir()
            (home / "AIFT-workspace").symlink_to(elsewhere)
            make_backup(b)
            p = self.restore(b, home)
            self.assertEqual(p.returncode, 2, p.stdout)
            self.assertIn("is a link", p.stderr)
            self.assertEqual((prof / "SOUL.md").read_text(), "keep")
            self.assertEqual(list(elsewhere.iterdir()), [])

    def test_links_and_traversal_refused(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            for kw in ({"link": True}, {"traversal": True}):
                b = Path(d) / "bad.tgz"
                make_backup(b, **kw)
                p = self.restore(b, home)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("BLOCKED", p.stderr)
            self.assertFalse((home / ".hermes").exists())
            self.assertFalse((Path(d) / "escape").exists())


class TermuxWebappConfigTest(unittest.TestCase):
    def cfg(self, path: Path):
        return subprocess.run([sys.executable, "-B", str(TX / "configure_webapp.py"), "--config", str(path),
                               "--host", "mysterion-agent.aifreedomtrust.com"], capture_output=True, text=True)

    def test_adds_block_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "config.yaml"
            c.write_text("model: x\n")
            self.assertEqual(self.cfg(c).returncode, 0)
            text = c.read_text()
            for line in ("  enabled: true", "  host: 127.0.0.1", "  port: 9120",
                         "  public_url: https://mysterion-agent.aifreedomtrust.com"):
                self.assertIn(line, text)
            self.assertEqual(self.cfg(c).returncode, 0)
            self.assertEqual(c.read_text(), text)

    def test_updates_existing_block_and_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "config.yaml"
            c.write_text("model: x\nwebapp:\n  enabled: false\n  port: 9999\n  isolate_listener: false\n"
                         "dashboard:\n  a: 1\n")
            self.assertEqual(self.cfg(c).returncode, 0)
            text = c.read_text()
            self.assertIn("model: x", text)
            self.assertIn("  isolate_listener: false", text)
            self.assertIn("dashboard:\n  a: 1", text)
            self.assertNotIn("9999", text)
            self.assertNotIn("enabled: false", text)
            self.assertEqual(text.count("webapp:"), 1)

    def test_keeps_the_blocks_own_indentation(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "config.yaml"
            c.write_text("model: x\nwebapp:\n    enabled: false\n    isolate_listener: false\nother: 1\n")
            self.assertEqual(self.cfg(c).returncode, 0)
            data = yaml.safe_load(c.read_text())
            self.assertEqual(data["webapp"], {"enabled": True, "host": "127.0.0.1", "port": 9120,
                                              "public_url": "https://mysterion-agent.aifreedomtrust.com",
                                              "isolate_listener": False})
            self.assertEqual(data["other"], 1)


if __name__ == "__main__":
    unittest.main()
