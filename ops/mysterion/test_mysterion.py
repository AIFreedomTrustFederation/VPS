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


if __name__ == "__main__":
    unittest.main()
