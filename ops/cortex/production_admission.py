"""Trusted admission for the existing Cortex promotion/rollback engine.

No credential is provided to the origin. Production requires a commissioned
root-owned controller, a dedicated non-root origin account, distinct private
stage-receipt key, pinned Federation App and three enrolled evidence roles.
The controller's gateway must already honor the protected active pointer.
"""
import fcntl
import importlib.util
import json
import os
import pwd
import shutil
import stat
import tempfile
from pathlib import Path

import promotion_contract as contract
import serve

HERE = Path(__file__).resolve().parent
BROKER = HERE.parent / "sovereign-runner" / "main-release-broker.py"
REQUIRED = ("stage_store", "origin_store", "stage_receipt", "preflight",
            "stage_receipt_key_file", "aift_os_root", "app_key_file",
            "producer_keys", "verifier_keys", "promotion_keys",
            "promotion_authorization", "promotion_state", "origin_user")


def root_managed(path, directory=True, private=False):
    contract.require(isinstance(path, Path) and path.is_absolute() and ".." not in path.parts,
                     "absolute root-managed path required")
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        contract.require(info.st_uid == 0 and not info.st_mode & 0o022,
                         "production path must be root-managed")
        if item != path or directory:
            contract.require(stat.S_ISDIR(info.st_mode), "expected real directory")
        else:
            contract.require(stat.S_ISREG(info.st_mode), "expected regular file")
    if private:
        contract.require(not path.stat().st_mode & 0o077, "private production path required")
    return path


def read_bounded(path, limit, private=False):
    root_managed(path, directory=False, private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        contract.require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                         and not info.st_mode & 0o022
                         and (not private or not info.st_mode & 0o077),
                         "unsafe production input")
        data = stream.read(limit + 1)
    contract.require(0 < len(data) <= limit, "production input exceeds bound")
    return data


def load_broker():
    root_managed(BROKER, directory=False)
    spec = importlib.util.spec_from_file_location("cortex_trusted_broker", BROKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install_verified_root(source, target, expected):
    """Copy only authenticated staged bytes into the existing origin store.

    This is not a route change. The store is root-managed and its writers
    serialize through one lock. The unprivileged origin cannot rewrite it.
    """
    root_managed(source)
    root_managed(target.parent)
    contract.require(source != target and not source.is_relative_to(target.parent)
                     and not target.is_relative_to(source), "origin and staging must be separate")
    lock = os.open(target.parent / ".origin-install.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(lock)
        contract.require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                         and not info.st_mode & 0o077, "unsafe origin installation lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(target):
            root_managed(target)
            contract.require(serve.root_digest(target) == expected, "existing origin root mismatch")
            return
        contract.require(serve.root_digest(source) == expected, "staged root changed")
        with tempfile.TemporaryDirectory(prefix=".origin-", dir=target.parent) as folder:
            candidate = Path(folder) / "release"
            shutil.copytree(source, candidate, symlinks=True)
            contract.require(serve.root_digest(candidate) == expected, "origin copy mismatch")
            for directory, dirs, files in os.walk(candidate, topdown=False):
                for name in files:
                    file = Path(directory) / name
                    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        contract.require(stat.S_ISREG(os.fstat(fd).st_mode), "nonregular origin file")
                        os.fchmod(fd, 0o444)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                os.chmod(directory, 0o555)
                sync_directory(directory)
            contract.require(not os.path.lexists(target), "origin already installed")
            candidate.rename(target)
            sync_directory(target.parent)
    finally:
        os.close(lock)


class Admission:
    def __init__(self, args, current):
        contract.require(os.geteuid() == 0, "production controller must run as root")
        contract.require(not args.allow_origin_writable_root and not args.fixture_mode,
                         "fixture opt-outs forbidden in production")
        contract.require(all(getattr(args, key, None) for key in REQUIRED),
                         "production authorization inputs incomplete")
        root_managed(HERE)
        for file in ("serve.py", "promote.py", "promotion_contract.py", "production_admission.py"):
            root_managed(HERE / file, directory=False)
        root_managed(args.runtime, private=True)
        root_managed(args.stage_store, private=True)
        root_managed(args.origin_store)
        root_managed(args.promotion_state, private=True)
        stores = (args.runtime, args.stage_store, args.origin_store, args.promotion_state)
        for i, left in enumerate(stores):
            for right in stores[i + 1:]:
                contract.require(not left.is_relative_to(right) and not right.is_relative_to(left),
                                 "production stores must be distinct and nonoverlapping")
        self.account = pwd.getpwnam(args.origin_user)
        contract.require(self.account.pw_uid >= 1000 and self.account.pw_gid != 0,
                         "dedicated non-root origin account required")
        self.args, self.current = args, current
        if current is not None:
            contract.require(current.get("fixture_only") is False
                             and contract.valid_hash(current.get("transition_id")),
                             "unaccepted active state requires operator recovery")
            contract.subject_ok(current.get("promotion_subject"))
        self.receipt = json.loads(read_bounded(args.stage_receipt, 65536, private=True),
                                  object_pairs_hook=contract.unique)
        self.envelope = json.loads(read_bounded(args.promotion_authorization, 65536, private=True),
                                   object_pairs_hook=contract.unique)
        self.preflight = read_bounded(args.preflight, 8 * 1024 * 1024)
        self.broker = load_broker()
        root_managed(args.stage_receipt_key_file, directory=False, private=True)
        root_managed(args.app_key_file, directory=False, private=True)
        root_managed(args.aift_os_root)
        for path in (args.promotion_keys, args.producer_keys, args.verifier_keys):
            root_managed(path)
        self.key = self.broker._read_private_key(args.stage_receipt_key_file)
        unsigned = dict(self.receipt)
        mac = unsigned.pop("stage_receipt_mac", None)
        import hmac
        contract.require(contract.valid_hash(mac) and hmac.compare_digest(mac, contract.stage_mac(unsigned, self.key)),
                         "invalid stage receipt authentication")
        base = {k:self.receipt.get(k) for k in contract.SUBJECT - {"sha", "preflight_sha256", "served_root_sha256"}}
        base["sha"] = self.receipt.get("commit")
        expected = self.receipt.get("served_root_sha256")
        self.subject = contract.subject_from_stage(self.receipt, base, self.preflight, expected, stage_key=self.key)
        name = self.subject["sha"] + "-" + self.subject["preflight_sha256"]
        staged = args.stage_store / name
        contract.require(self.receipt.get("staged_path") == str(staged), "stage path identity mismatch")
        root_managed(staged)
        self.root = args.origin_store / name
        if args.rollback:
            contract.require(current is not None and current.get("previous_promotion_subject") == self.subject
                             and current.get("previous_bundle") == str(self.root)
                             and current.get("previous_commit") == self.subject["sha"]
                             and current.get("previous_digest") == expected,
                             "rollback target must be a previously accepted production release")
        else:
            contract.require(args.bundle == self.root and args.expected_commit == self.subject["sha"]
                             and args.expected_digest == expected, "requested origin differs from signed subject")
        self.api, evidence = self.broker._app_api(args.aift_os_root, args.app_key_file)
        self.roles = [self.broker._trusted_registry(path, evidence) for path in
                      (args.promotion_keys, args.producer_keys, args.verifier_keys)]
        provenance = self.receipt.get("provenance")
        contract.require(isinstance(provenance, dict)
                         and provenance.get("producer_key_id") in self.roles[1].keys
                         and provenance.get("verifier_key_id") in self.roles[2].keys
                         and provenance.get("verifier_envelope_sha256") == self.subject["verification_receipt_sha256"],
                         "staging provenance roles not currently enrolled")
        self.verify(expected)
        install_verified_root(staged, self.root, expected)

    def current_main(self):
        result = self.api.request("GET", f"/repos/{contract.REPO}/git/ref/heads/main")
        obj = result.get("object", {})
        sha = obj.get("sha")
        import re
        contract.require(result.get("ref") == "refs/heads/main" and obj.get("type") == "commit"
                         and isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha),
                         "authenticated canonical main unavailable")
        return sha

    def verify(self, observed):
        main = self.current_main()
        if self.args.rollback:
            active = {"active_sha": self.current["commit"], "active_root_sha256": self.current["digest"],
                      "active_transition_id": self.current["transition_id"]}
            return contract.verify_rollback(self.envelope, self.subject, observed, main, active, *self.roles)
        return contract.verify_promotion(self.envelope, self.subject, observed, main, *self.roles)

    def reserve(self, health, identity):
        boundary = health.get("write_boundary", {})
        contract.require(identity["uid"] == self.account.pw_uid and
                         boundary.get("origin_uid") == self.account.pw_uid and
                         boundary.get("origin_can_modify") is False and
                         health.get("digest") == self.subject["served_root_sha256"],
                         "origin is not independently write-protected")
        root_managed(self.root)
        observed = serve.root_digest(self.root)
        transition_id = self.verify(observed)
        active = self.current["transition_id"] if self.args.rollback else None
        contract.reserve_promotion(self.args.promotion_state, self.subject, transition_id,
                                   active_transition_id=active)
        return {"fixture_only": False, "transition_id": transition_id,
                "promotion_subject": self.subject,
                "promotion_action": "rollback" if self.args.rollback else "promote"}
