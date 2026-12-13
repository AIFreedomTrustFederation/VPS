"""Cortex promotion authorization. Verification and reservation only, no routing."""
import hashlib
import hmac
import json
import os
import re
import stat
import time
from pathlib import Path

REPO = "AIFreedomTrustFederation/c-848263"
SCHEMA = "aift.cortex.promotion-authorization.v1"
DOMAIN = b"aift.cortex.promotion-authorization.v1\x00"
STAGE_DOMAIN = b"aift.cortex.stage-receipt.v1\x00"
ROLLBACK_SCHEMA = "aift.cortex.rollback-authorization.v1"
ROLLBACK_DOMAIN = b"aift.cortex.rollback-authorization.v1\x00"
ROLLBACK_BINDING = {"main_sha", "active_sha", "active_root_sha256", "active_transition_id"}
SUBJECT = {"repository", "ref", "sha", "bundle_id", "bundle_sha256",
           "preflight_sha256", "served_root_sha256", "verification_receipt_sha256"}
FIELDS = SUBJECT | {"schema", "action", "key_id", "host", "issued_at", "expires_at"}
HEX = re.compile(r"[a-f0-9]{64}\Z")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\Z")
MAX_FILES = 10000
MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_LIFETIME = 300


class Rejected(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Rejected(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def unique(pairs):
    out = {}
    for k, v in pairs:
        require(k not in out, "duplicate JSON field")
        out[k] = v
    return out


def valid_hash(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def inventory_root_sha256(files):
    """The origin serialization, not the outer bundle hash."""
    require(isinstance(files, list) and 0 < len(files) <= MAX_FILES, "invalid inventory count")
    names, dirs, lines, total = set(), {}, [], 0
    for item in files:
        require(isinstance(item, dict), "invalid file entry")
        path, size, sha = item.get("path"), item.get("size"), item.get("sha256")
        require(isinstance(path, str) and 0 < len(path.encode("utf-8")) <= 400
                and not any(ord(c) < 32 or ord(c) == 127 for c in path)
                and "\\" not in path and ":" not in path
                and all(p not in ("", ".", "..") for p in path.split("/")), "unsafe path")
        require(type(size) is int and 0 <= size <= MAX_FILE and valid_hash(sha), "invalid file identity")
        folded = path.casefold()
        require(folded not in names and folded not in dirs, "duplicate or file/directory collision")
        names.add(folded)
        parts = path.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            key = parent.casefold()
            require(key not in names and dirs.setdefault(key, parent) == parent, "directory collision")
        total += size
        require(total <= MAX_TOTAL, "inventory exceeds quota")
        lines.append(f"{path}\n{size}\n{sha}")
    require({"index.html", "release-marker.json"} <= {item["path"] for item in files}, "missing required files")
    require(any(item["path"] == "index.html" and item["size"] > 0 for item in files), "empty index")
    return digest("\n".join(sorted(lines)).encode("utf-8"))


def subject_ok(subject):
    require(isinstance(subject, dict) and set(subject) == SUBJECT, "unexpected subject fields")
    require(subject["repository"] == REPO and subject["ref"] == "refs/heads/main", "wrong source")
    sha, bid = subject["sha"], subject["bundle_id"]
    require(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha), "wrong commit")
    require(isinstance(bid, str) and len(bid) <= 100 and re.fullmatch(sha + r"-[0-9]+-[0-9]+", bid),
            "wrong bundle identity")
    require(all(valid_hash(subject[k]) for k in SUBJECT if k.endswith("sha256")), "invalid digest")
    return subject


def stage_mac(receipt, key):
    require(isinstance(key, bytes) and 32 <= len(key) <= 4096, "invalid stage receipt key")
    return hmac.new(key, STAGE_DOMAIN + canonical(receipt), hashlib.sha256).hexdigest()


def subject_from_stage(receipt, verified_subject, preflight_bytes, observed_root_sha256, *, stage_key):
    """Authenticate stage output under the distinct broker receipt key."""
    require(isinstance(receipt, dict), "invalid staging receipt")
    unsigned = dict(receipt)
    mac = unsigned.pop("stage_receipt_mac", None)
    require(valid_hash(mac) and hmac.compare_digest(mac, stage_mac(unsigned, stage_key)),
            "invalid stage receipt authentication")
    base = SUBJECT - {"preflight_sha256", "served_root_sha256"}
    require(isinstance(verified_subject, dict) and set(verified_subject) == base, "invalid verified subject")
    require(receipt.get("schema") == "aift.cortex.broker-stage-receipt.v1"
            and receipt.get("outcome") == "STAGED_NOT_PUBLISHED"
            and receipt.get("fixture_only") is False and receipt.get("release_authorized") is False,
            "non-live or invalid staging receipt")
    for k in ("repository", "ref", "bundle_id", "bundle_sha256", "verification_receipt_sha256"):
        require(receipt.get(k) == verified_subject[k], "staging subject mismatch")
    require(receipt.get("commit") == verified_subject["sha"], "staging commit mismatch")
    require(isinstance(preflight_bytes, bytes) and 0 < len(preflight_bytes) <= 8 * 1024 * 1024,
            "invalid preflight size")
    require(receipt.get("preflight_sha256") == digest(preflight_bytes), "preflight digest mismatch")
    report = json.loads(preflight_bytes, object_pairs_hook=unique)
    require(isinstance(report, dict) and report.get("schema") == "aift.public-artifact-preflight.v1"
            and report.get("passed") is True and report.get("errors") == [], "preflight rejected")
    root = inventory_root_sha256(report.get("files"))
    require(root == observed_root_sha256 == receipt.get("served_root_sha256"), "staged root mismatch")
    return subject_ok(dict(verified_subject, preflight_sha256=digest(preflight_bytes), served_root_sha256=root))


def verify_promotion(envelope, expected, observed_root_sha256, current_main, promotion_keys,
                     producer_keys, verifier_keys, *, now=None):
    """Use the enrolled AIFT-OS TrustedKeys interface. No routing authority by itself."""
    subject_ok(expected)
    require(expected["sha"] == current_main, "canonical main changed")
    require(expected["served_root_sha256"] == observed_root_sha256, "origin digest mismatch")
    return _verify_envelope(envelope, expected, SCHEMA, "promote", DOMAIN,
                            promotion_keys, producer_keys, verifier_keys, now=now)


def verify_rollback(envelope, expected, observed_root_sha256, current_main, active,
                    promotion_keys, producer_keys, verifier_keys, *, now=None):
    """Rollback is a distinct authorization tied to the exact active transition."""
    subject_ok(expected)
    require(expected["served_root_sha256"] == observed_root_sha256, "origin digest mismatch")
    require(isinstance(active, dict) and set(active) == ROLLBACK_BINDING - {"main_sha"},
            "invalid active transition")
    require(isinstance(current_main, str) and re.fullmatch(r"[a-f0-9]{40}", current_main)
            and isinstance(active["active_sha"], str) and re.fullmatch(r"[a-f0-9]{40}", active["active_sha"])
            and valid_hash(active["active_root_sha256"]) and valid_hash(active["active_transition_id"]),
            "invalid active transition identity")
    return _verify_envelope(envelope, dict(expected, main_sha=current_main, **active),
                            ROLLBACK_SCHEMA, "rollback", ROLLBACK_DOMAIN,
                            promotion_keys, producer_keys, verifier_keys, now=now)


def _verify_envelope(envelope, expected, schema, action, domain,
                     promotion_keys, producer_keys, verifier_keys, *, now=None):
    require(isinstance(envelope, dict) and set(envelope) == {"statement", "signature"}, "invalid envelope")
    statement, signature = envelope["statement"], envelope["signature"]
    require(isinstance(statement, dict) and set(statement) == set(expected) | (FIELDS - SUBJECT)
            and isinstance(signature, str) and len(signature) == 88, "invalid statement")
    require(statement["schema"] == schema and statement["action"] == action, "wrong authorization purpose")
    require(all(statement[k] == expected[k] for k in expected), "authorization subject mismatch")
    kid, host = statement["key_id"], statement["host"]
    require(valid_hash(kid) and isinstance(host, str) and HOST.fullmatch(host), "invalid signer")
    roles = (promotion_keys, producer_keys, verifier_keys)
    require(all(bool(registry.keys) for registry in roles), "empty trusted role registry")
    for i, left in enumerate(roles):
        for right in roles[i + 1:]:
            require(not (set(left.keys) & set(right.keys)) and
                    not (set(left.hosts.values()) & set(right.hosts.values())), "role overlap")
    now = int(time.time()) if now is None else now
    issued, expires = statement["issued_at"], statement["expires_at"]
    require(type(issued) is int and type(expires) is int and type(now) is int
            and issued <= now < expires and 0 < expires - issued <= MAX_LIFETIME,
            "expired or invalid authorization lifetime")
    require(promotion_keys.host_of(kid) == host and
            promotion_keys.verify(domain + canonical(statement), signature, kid), "invalid transition signature")
    return digest(domain + canonical(statement))


def reserve_promotion(state: Path, subject, authorization_id, *, active_transition_id=None):
    """One durable attempt per commit. No retry after uncertain external effect.

    Call inside the trusted serialized promotion gate after live authorization
    and fresh main verification. This reservation alone does not grant routing.
    """
    subject_ok(subject)
    require(valid_hash(authorization_id), "invalid authorization identifier")
    require(active_transition_id is None or valid_hash(active_transition_id), "invalid rollback transition")
    require(state.is_absolute() and ".." not in state.parts, "absolute state required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for component in state.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "private promotion state required")
        name = (subject["sha"] + ".promotion-reserved.json" if active_transition_id is None
                else active_transition_id + ".rollback-reserved.json")
        try:
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError as exc:
            raise Rejected("promotion already reserved; reconcile before retry") from exc
        with os.fdopen(out, "wb") as stream:
            stream.write(canonical({"subject": subject, "authorization_id": authorization_id,
                                    "active_transition_id": active_transition_id,
                                    "outcome": "RESERVED_NOT_PUBLISHED"}))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(fd)
    finally:
        os.close(fd)
