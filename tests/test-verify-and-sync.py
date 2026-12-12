"""Tests for scripts/aift-verify-and-sync.sh. Fully offline: the "remotes" are local bare repos, the GitHub
API and the Cloudflare DoH / Worker endpoints are a local mock server, and gh is stubbed as unauthenticated.
Nothing touches the network, real DNS, GitHub, Cloudflare or real secrets; every run uses a throw-away HOME."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/aift-verify-and-sync.sh"
HAVE_NODE = shutil.which("node") is not None
DKIM = "v=DKIM1; h=sha256; k=rsa; p=" + "A" * 120
SPF = "v=spf1 include:_spf.mx.cloudflare.net ~all"
MX = [f"{p} route{n}.mx.cloudflare.net." for p, n in ((90, 1), (56, 2), (82, 3))]
DNS = {
    ("aifreedomtrust.com", "MX"): MX,
    ("aifreedomtrust.com", "TXT"): [SPF],
    ("cf2024-1._domainkey.aifreedomtrust.com", "TXT"): [DKIM],
    ("_dmarc.aifreedomtrust.com", "TXT"): ["v=DMARC1; p=none;"],
    ("_dmarc.mail.aifreedomtrust.com", "TXT"): ["v=DMARC1; p=none;"],
    ("cf-bounce.mail.aifreedomtrust.com", "MX"): MX,
    ("cf-bounce.mail.aifreedomtrust.com", "TXT"): [SPF],
    ("cf-bounce._domainkey.mail.aifreedomtrust.com", "TXT"): [DKIM],
}
NODE_TEST = "import test from 'node:test';\ntest('ok', () => {});\n"


class Mock(BaseHTTPRequestHandler):
    state = {"disabled": True, "send_status": None, "dns_drop": set()}
    pulls = {}
    sends = []

    def log_message(self, *a):
        pass

    def _json(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/dns-query", "/resolve"):
            name, typ = q["name"][0], q["type"][0]
            if (name, typ) in Mock.state["dns_drop"]:
                return self._json(200, {"Status": 0})
            code = {"MX": 15, "TXT": 16}[typ]
            ans = []
            for d in DNS.get((name, typ), []):
                ans.append({"type": code, "data": d if typ == "MX" else '"%s"' % d})
            return self._json(200, {"Status": 0, "Answer": ans} if ans else {"Status": 0})
        if u.path == "/healthz":
            return self._json(200, {"status": "disabled" if Mock.state["disabled"] else "ok"})
        m = re.match(r"^/repos/[^/]+/([^/]+)/pulls$", u.path)
        if m:
            return self._json(200, Mock.pulls.get(m.group(1), []))
        return self._json(404, {"error": "not_found"})

    def do_POST(self):
        Mock.sends.append(self.path)
        n = int(self.headers.get("content-length") or 0)
        self.rfile.read(n)
        if self.path == "/v1/send":
            if Mock.state["send_status"]:
                return self._json(Mock.state["send_status"], {"status": "accepted"})
            if Mock.state["disabled"]:
                return self._json(503, {"error": "relay_disabled"})
            return self._json(401, {"error": "signature_missing"})
        return self._json(404, {"error": "not_found"})


def run(cmd, cwd=None, env=None, check=True, input=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise AssertionError(f"{cmd} failed: {r.stdout}{r.stderr}")
    return r


class ScriptContract(unittest.TestCase):
    text = SCRIPT.read_text(encoding="utf-8")

    def test_conventions(self):
        self.assertTrue(self.text.startswith("#!/usr/bin/env bash\n"))
        self.assertIn("set -Eeuo pipefail", self.text)
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertEqual(run(["bash", "-n", str(SCRIPT)], check=False).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck_clean(self):
        r = run(["shellcheck", "-S", "style", str(SCRIPT)], check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_never_forces_or_pipes_to_shell_or_sends_mail(self):
        code = "\n".join(l for l in self.text.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r"push[^\n]*(--force|--force-with-lease|\s-f\b|\+main)")
        self.assertNotRegex(code, r"curl[^\n|]*\|\s*(ba|z)?sh")
        self.assertNotIn("--insecure", code)
        self.assertNotRegex(code, r"curl[^\n]*\s-k\s")
        self.assertNotIn("sudo", code)
        self.assertNotRegex(code, r"reset --hard|clean -[a-z]*f|checkout -f|branch -D")
        self.assertNotRegex(code, r"(?i)sendmail|swaks|\bRCPT TO\b|MAIL FROM")
        # the only POST to the Worker is the empty unsigned probe
        self.assertEqual(len(re.findall(r"method: 'POST'", self.text)), 1)
        self.assertIn("body: '{}'", self.text)

    def test_merge_needs_the_full_word_and_default_is_dry_run(self):
        self.assertIn('MODE=dry-run', self.text)
        self.assertIn('"$ans" != "MERGE"', self.text)
        self.assertIn("PUSHING TO main STARTS DEPLOY WORKFLOWS", self.text)

    def test_help_and_flag_errors(self):
        r = run(["bash", str(SCRIPT), "--help"], check=False)
        self.assertEqual(r.returncode, 0)
        for flag in ("--dry-run", "--merge", "--skip-live", "--help"):
            self.assertIn(flag, r.stdout)
        self.assertEqual(run(["bash", str(SCRIPT), "--dry-run", "--merge"], check=False).returncode, 2)
        self.assertEqual(run(["bash", str(SCRIPT), "--merge", "--dry-run"], check=False).returncode, 2)
        self.assertEqual(run(["bash", str(SCRIPT), "--nope"], check=False).returncode, 2)

    def test_sanitizer_removes_ips_and_device_ids(self):
        sample = "\n".join([
            "ip 203.0.113.77 and ::1 and 2001:db8:85a3::8a2e:370:7334 and fe80::1",
            "time 10:39:05 stays",
            "ro.serialno: ABCD1234EF56",
            "ICCID=8901260123456789012",
            "android_id 9774d56d682e549c",
            "adb-R5CT12ABCDE-xyz123._adb-tls-connect._tcp",
            "token ghp_" + "a" * 36,
            "https://user:pw@github.com/x/y.git",
        ])
        r = run(["bash", str(SCRIPT), "--sanitize"], input=sample, env={**os.environ, "HOME": "/home/someone"})
        out = r.stdout
        for leaked in ("203.0.113.77", "2001:db8", "ABCD1234EF56", "8901260123456789012", "9774d56d682e549c", "R5CT12ABCDE", "ghp_", "user:pw"):
            self.assertNotIn(leaked, out)
        self.assertIn("10:39:05", out)
        self.assertIn("<ip>", out)


@unittest.skipUnless(HAVE_NODE, "node not installed")
class OfflineRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Mock)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aift-vs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text("#!/bin/sh\nexit 1\n")
        (self.bin / "gh").chmod(0o755)
        Mock.state.update({"disabled": True, "send_status": None, "dns_drop": set()})
        Mock.sends.clear()
        self.git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": str(self.home)}
        self.remotes = {}
        self.make_remote("VPS", "ops/mail/termux/test/a.test.mjs", "feat/federation-mail-relay",
                         {"cloudflare/mail-worker/wrangler.jsonc": '{\n  "vars": {\n    "MAIL_RELAY_DISABLED": "1"\n  }\n}\n',
                          "mail.txt": "mail\n"})
        self.make_remote("www.aifreedomtrust.com", ".github/federation-mcp-candidate/tests/a.test.mjs", "fiam/fiam41-email-verification",
                         {"email.txt": "email\n"})
        Mock.pulls = {
            "VPS": [self.pr("feat/federation-mail-relay"), self.pr("docs/other"), self.pr("fork-branch", fork=True)],
            "www.aifreedomtrust.com": [self.pr("fiam/fiam41-email-verification")],
        }

    @staticmethod
    def pr(branch, fork=False):
        return {"head": {"ref": branch, "repo": {"full_name": "fork/x" if fork else "o/r"}}, "base": {"repo": {"full_name": "o/r"}}}

    def git(self, cwd, *args, check=True):
        return run(["git", *args], cwd=cwd, env=self.git_env, check=check)

    def make_remote(self, name, test_path, feature, feature_files):
        work = self.tmp / f"seed-{name}"
        bare = self.tmp / f"{name}.git"
        run(["git", "init", "-q", "-b", "main", str(work)], env=self.git_env)
        (work / test_path).parent.mkdir(parents=True)
        (work / test_path).write_text(NODE_TEST)
        (work / "shared.txt").write_text("base\n")
        self.git(work, "add", "-A")
        self.git(work, "commit", "-qm", "base")
        for br, files in ((feature, feature_files), ("docs/other", {"other.txt": "o\n"})):
            self.git(work, "checkout", "-q", "-b", br, "main")
            for rel, txt in files.items():
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_text(txt)
            self.git(work, "add", "-A")
            self.git(work, "commit", "-qm", f"add {br}")
        self.git(work, "checkout", "-q", "main")
        run(["git", "clone", "-q", "--bare", str(work), str(bare)], env=self.git_env)
        self.remotes[name] = (bare, work)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("AIFT_", "GIT_"))}
        base = f"http://127.0.0.1:{self.port}"
        e.update({
            "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "AIFT_REPOS_DIR": str(self.tmp / "repos"), "AIFT_MAIL_HOME": str(self.tmp / "maildata"),
            "AIFT_VPS_URL": str(self.remotes["VPS"][0]), "AIFT_WWW_URL": str(self.remotes["www.aifreedomtrust.com"][0]),
            "AIFT_API_BASE": base, "AIFT_DOH_URL": f"{base}/dns-query", "AIFT_DOH2_URL": f"{base}/resolve",
            "AIFT_WORKER_URL": base, "AIFT_WWW_EXTRA": "docs/other", "AIFT_VPS_EXTRA": "docs/other",
        })
        e.update(extra)
        return e

    def script(self, *args, answer=None, **env):
        e = self.env(**env)
        if answer is not None:
            f = self.tmp / "answer"
            f.write_text(answer + "\n")
            e["AIFT_VERIFY_INPUT"] = str(f)
        return run(["bash", str(SCRIPT), *args], env=e, check=False, input="")

    def remote_main(self, name):
        return self.git(self.remotes[name][0], "rev-parse", "main").stdout.strip()

    def clone_dir(self, name):
        return self.tmp / "repos" / name

    def test_dry_run_syncs_verifies_and_changes_nothing_remote(self):
        before = {n: self.remote_main(n) for n in self.remotes}
        r = self.script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ALL CHECKS PASSED", r.stdout)
        self.assertIn("DRY RUN: nothing merged", r.stdout)
        self.assertIn("open PR branches: 2 (via api)", r.stdout)  # fork PR excluded
        for n in self.remotes:
            self.assertEqual(self.remote_main(n), before[n])
            self.assertTrue((self.clone_dir(n) / ".git").exists())
        branches = self.git(self.clone_dir("VPS"), "branch", "--format=%(refname:short)").stdout.split()
        self.assertEqual(sorted(branches), ["docs/other", "feat/federation-mail-relay", "main"])
        self.assertNotIn("fork-branch", branches)
        # log: exists, private, sanitized
        logs = list((self.tmp / "maildata").glob("verify-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)
        log = logs[0].read_text()
        self.assertNotRegex(log, r"\b\d{1,3}(\.\d{1,3}){3}\b")
        self.assertIn("PASS vps@feat/federation-mail-relay", log)
        self.assertEqual(list((self.tmp / "maildata").glob("verify-work-*")), [])  # worktrees cleaned
        self.assertEqual(Mock.sends.count("/v1/send"), 1)  # exactly one unsigned probe, nothing else posted
        # rerun is idempotent
        r2 = self.script("--dry-run")
        self.assertEqual(r2.returncode, 0, r2.stdout)

    def test_fast_forwards_main_and_pr_branches_when_remote_moves(self):
        self.assertEqual(self.script().returncode, 0)
        work = self.remotes["VPS"][1]
        self.git(work, "checkout", "-q", "main")
        (work / "new.txt").write_text("n\n")
        self.git(work, "add", "-A"); self.git(work, "commit", "-qm", "main moves")
        self.git(work, "push", "-q", str(self.remotes["VPS"][0]), "main")
        self.git(work, "checkout", "-q", "docs/other")
        (work / "o2.txt").write_text("n\n")
        self.git(work, "add", "-A"); self.git(work, "commit", "-qm", "pr moves")
        self.git(work, "push", "-q", str(self.remotes["VPS"][0]), "docs/other")
        r = self.script()
        self.assertEqual(r.returncode, 0, r.stdout)
        c = self.clone_dir("VPS")
        self.assertEqual(self.git(c, "rev-parse", "main").stdout, self.git(c, "rev-parse", "origin/main").stdout)
        self.assertEqual(self.git(c, "rev-parse", "docs/other").stdout, self.git(c, "rev-parse", "origin/docs/other").stdout)
        self.assertIn("2 fast-forwarded", r.stdout)

    def test_dirty_tree_stops_and_keeps_the_work(self):
        self.assertEqual(self.script().returncode, 0)
        c = self.clone_dir("VPS")
        (c / "shared.txt").write_text("my local work\n")
        r = self.script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("uncommitted change", r.stdout)
        self.assertEqual((c / "shared.txt").read_text(), "my local work\n")
        r = self.script("--stash")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual((c / "shared.txt").read_text(), "base\n")
        self.assertIn("stash@{0}", self.git(c, "stash", "list").stdout + "stash@{0}")
        self.assertEqual(len(self.git(c, "stash", "list").stdout.strip().splitlines()), 1)

    def test_local_main_that_is_not_origin_is_never_touched(self):
        self.assertEqual(self.script().returncode, 0)
        c = self.clone_dir("VPS")
        self.git(c, "checkout", "-q", "main")
        (c / "mine.txt").write_text("m\n")
        self.git(c, "add", "-A"); self.git(c, "commit", "-qm", "unpushed")
        mine = self.git(c, "rev-parse", "main").stdout
        r = self.script("--merge", answer="MERGE")
        self.assertEqual(r.returncode, 1)
        self.assertIn("local main is not origin/main", r.stdout)
        self.assertEqual(self.git(c, "rev-parse", "main").stdout, mine)

    def test_merge_cancelled_unless_full_word(self):
        before = {n: self.remote_main(n) for n in self.remotes}
        for ans in ("merge", "yes", "MER", ""):
            r = self.script("--merge", answer=ans)
            self.assertEqual(r.returncode, 1, ans)
            self.assertIn("Cancelled", r.stdout)
            self.assertIn("PUSHING TO main STARTS DEPLOY WORKFLOWS", r.stdout)
            self.assertIn("www.aifreedomtrust.com: deploys the MCP gateway", r.stdout)
        for n in self.remotes:
            self.assertEqual(self.remote_main(n), before[n])

    def test_merge_with_full_word_merges_and_pushes_without_force(self):
        r = self.script("--merge", answer="MERGE")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS push vps", r.stdout)
        self.assertIn("PASS push www", r.stdout)
        for name, feat in (("VPS", "feat/federation-mail-relay"), ("www.aifreedomtrust.com", "fiam/fiam41-email-verification")):
            bare = self.remotes[name][0]
            self.git(bare, "merge-base", "--is-ancestor", feat, "main")
            self.assertEqual(self.remote_main(name), self.git(self.clone_dir(name), "rev-parse", "main").stdout.strip())
        self.assertNotIn("docs/other", self.git(self.remotes["VPS"][0], "log", "--format=%s", "main").stdout)
        # second run: nothing left to merge
        r = self.script("--merge", answer="MERGE")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("Nothing to merge", r.stdout)

    def test_live_check_failure_blocks_merge(self):
        Mock.state["send_status"] = 202  # a worker that accepts an unsigned send would be a real failure
        before = {n: self.remote_main(n) for n in self.remotes}
        r = self.script("--merge", answer="MERGE")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL worker rejects unsigned send", r.stdout)
        self.assertIn("MERGE REFUSED", r.stdout)
        for n in self.remotes:
            self.assertEqual(self.remote_main(n), before[n])

    def test_dns_drift_is_a_failure(self):
        Mock.state["dns_drop"].add(("_dmarc.mail.aifreedomtrust.com", "TXT"))
        r = self.script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL dns DMARC mail. p=none", r.stdout)

    def test_expectation_follows_the_branch_and_flags(self):
        Mock.state["disabled"] = False  # worker unlocked, repo says MAIL_RELAY_DISABLED=1 -> drift
        r = self.script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL worker /healthz", r.stdout)
        r = self.script("--expect-unlocked")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_skip_live_and_skip_sync_refuse_to_merge(self):
        self.assertEqual(self.script().returncode, 0)
        before = {n: self.remote_main(n) for n in self.remotes}
        r = self.script("--merge", "--skip-live", answer="MERGE")
        self.assertEqual(r.returncode, 1)
        self.assertIn("live checks were skipped", r.stdout)
        r = self.script("--merge", "--skip-sync", answer="MERGE")
        self.assertEqual(r.returncode, 1)
        self.assertIn("sync was skipped", r.stdout)
        for n in self.remotes:
            self.assertEqual(self.remote_main(n), before[n])

    def test_merge_conflict_is_aborted_and_reported(self):
        work = self.remotes["VPS"][1]
        for br, txt in (("feat/federation-mail-relay", "mail side\n"), ("feat/conflict", "other side\n")):
            self.git(work, "checkout", "-q", br if br != "feat/conflict" else "main")
            if br == "feat/conflict":
                self.git(work, "checkout", "-q", "-b", br)
            (work / "shared.txt").write_text(txt)
            self.git(work, "add", "-A"); self.git(work, "commit", "-qm", f"touch shared {br}")
            self.git(work, "push", "-q", str(self.remotes["VPS"][0]), br)
        before = self.remote_main("VPS")
        r = self.script("--merge", answer="MERGE", AIFT_VPS_MERGE="feat/federation-mail-relay feat/conflict")
        self.assertEqual(r.returncode, 1)
        self.assertIn("CONFLICT (merge aborted)", r.stdout)
        self.assertIn("MERGE REFUSED", r.stdout)
        self.assertEqual(self.remote_main("VPS"), before)


if __name__ == "__main__":
    unittest.main()
