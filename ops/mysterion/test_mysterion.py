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

    def test_port_in_use_without_hermes_fails_with_hermes_warns(self):
        busy = dict(port_state=lambda port: "in-use")
        self.assertEqual(status(host_check.check(deps(**busy)), "webapp-port"), "fail")
        with_hermes = deps(which=lambda t: f"/usr/bin/{t}", **busy)
        r = host_check.check(with_hermes)
        self.assertEqual(status(r, "webapp-port"), "warn")
        self.assertTrue(r["ready"])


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


FAKE = """#!/usr/bin/env bash
printf '%s\\0' "$(basename "$0")" "$@" >> "$AIFT_TEST_LOG"; printf '\\n' >> "$AIFT_TEST_LOG"
if [[ "$(basename "$0")" == incus && "$1" == exec && "$*" == *"getent passwd"* ]]; then
  echo "mysterion:x:1001:1002::/home/mysterion:/bin/bash"; fi
if [[ -n "${AIFT_TEST_FAIL_PULL:-}" && ( "$*" == *"file pull"* || "$*" == *":AIFT-reports/"* ) ]]; then exit 1; fi
exit 0
"""


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.bin = t / "bin"; self.bin.mkdir()
        for name in ("incus", "ssh", "scp"):
            f = self.bin / name; f.write_text(FAKE); f.chmod(0o755)
        self.log = t / "calls.log"
        self.script = t / "genesis.sh"; self.script.write_text("#!/usr/bin/env bash\necho hi\n")
        self.digest = hashlib.sha256(self.script.read_bytes()).hexdigest()
        self.reports = t / "reports"

    def tearDown(self):
        self.tmp.cleanup()

    def launch(self, *args, **extra):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", AIFT_TEST_LOG=str(self.log),
                   HOME=self.tmp.name, **extra)
        return subprocess.run(["bash", str(HERE / "launch.sh"), *args], capture_output=True,
                              text=True, env=env, check=False)

    def calls(self):
        if not self.log.exists():
            return []
        return [ln.strip("\0").split("\0") for ln in self.log.read_text().split("\n") if ln.strip("\0")]

    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(HERE / "launch.sh")]).returncode, 0)

    def test_digest_mismatch_copies_nothing(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script), "--sha256", "0" * 64)
        self.assertEqual(p.returncode, 2)
        self.assertIn("does not match", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_rejects_bad_targets_and_root(self):
        for target in ("gcloud:vm", "incus:Bad;x", "ssh:root@host", "ssh:a b", "ssh:-oProxyCommand=x"):
            with self.subTest(target=target):
                p = self.launch("--target", target, "--script", str(self.script), "--sha256", self.digest)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn("BLOCKED:", p.stderr)
        p = self.launch("--target", "incus:m", "--script", str(self.script), "--sha256", self.digest,
                        "--user", "root")
        self.assertEqual(p.returncode, 2)
        self.assertIn("not root", p.stderr)
        p = self.launch("--script", str(self.script), "--target")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--target needs a value", p.stderr)
        p = self.launch("stray", "--target", "incus:m")
        self.assertIn("unknown argument", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_report_exits_3(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script),
                        "--sha256", self.digest, "--report-dir", str(self.reports), AIFT_TEST_FAIL_PULL="1")
        self.assertEqual(p.returncode, 3, p.stderr)
        p = self.launch("--target", "ssh:host_alias", "--script", str(self.script),
                        "--sha256", self.digest, "--report-dir", str(self.reports), AIFT_TEST_FAIL_PULL="1")
        self.assertEqual(p.returncode, 3, p.stderr)

    def test_incus_flow(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script),
                        "--sha256", self.digest, "--report-dir", str(self.reports))
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.calls()
        self.assertEqual([c[:3] for c in calls],
                         [["incus", "exec", "mysterion"], ["incus", "file", "push"],
                          ["incus", "exec", "mysterion"], ["incus", "exec", "mysterion"],
                          ["incus", "file", "pull"]])
        push = calls[1]
        self.assertEqual(push[push.index("--uid") + 1], "1001")
        self.assertEqual(push[push.index("--gid") + 1], "1002")
        self.assertEqual(push[-2], str(self.script.resolve()))
        self.assertTrue(push[-1].startswith("mysterion/home/mysterion/aift-mysterion-"))
        run = calls[2]
        self.assertIn("runuser", run)
        cmd = run[-1]
        self.assertIn("AIFT_ON_VM=1", cmd)
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1001", cmd)
        self.assertEqual(calls[3][-4:-1], ["rm", "-f", "--"])
        self.assertIn("--", calls[4])
        self.assertTrue(calls[4][-2].startswith("mysterion/home/mysterion/AIFT-reports/AIFT-MYSTERION-GENESIS-"))
        self.assertTrue(self.reports.is_dir())
        self.assertNotIn("gcloud", self.log.read_text())

    def test_ssh_flow(self):
        p = self.launch("--target", "ssh:mysterion@node1.example", "--script", str(self.script),
                        "--sha256", self.digest, "--report-dir", str(self.reports))
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.calls()
        self.assertEqual([c[0] for c in calls], ["scp", "ssh", "scp"])
        self.assertTrue(calls[0][-1].startswith("mysterion@node1.example:aift-mysterion-"))
        self.assertIn("AIFT_ON_VM=1", calls[1][-1])
        self.assertIn("rm -f", calls[1][-1])
        self.assertEqual(calls[1][-2], "mysterion@node1.example")
        self.assertEqual(calls[1][-3], "--")

    def test_dry_run_calls_nothing(self):
        p = self.launch("--target", "incus:mysterion", "--script", str(self.script),
                        "--sha256", self.digest, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("incus file push", p.stdout)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
