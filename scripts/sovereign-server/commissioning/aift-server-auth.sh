#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$HOME/.local/share/aift-server"
CONTROL="$HOME/aift-tools/aift-server-control.py"

OUT="$ROOT/evidence/auth-$(date -u +%Y%m%dT%H%M%SZ)"

mkdir -p "$OUT" "$ROOT/secrets"

echo "========== VERIFY EXISTING SERVICE =========="

python3 -B "$CONTROL" status

echo "========== CONFIGURE PRIVATE AUTHENTICATION =========="

python3 -B - "$ROOT" "$CONTROL" "$OUT" <<'PY'
import os
import re
import secrets
import stat
import sys
from pathlib import Path

root, control, out = map(Path, sys.argv[1:])

folder = root / "secrets"

assert folder.is_dir()
assert not folder.is_symlink()
assert folder.stat().st_uid == os.getuid()

folder.chmod(0o700)

token = folder / "dashboard.token"

if not token.exists():

    fd = os.open(
        token,
        os.O_WRONLY | os.O_CREAT |
        os.O_EXCL | os.O_NOFOLLOW,
        0o600
    )

    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32) + "\n")
        f.flush()
        os.fsync(f.fileno())

    print("Private dashboard token created.")

else:
    print("Existing dashboard token preserved.")

info = token.lstat()

assert stat.S_ISREG(info.st_mode)
assert info.st_uid == os.getuid()
assert stat.S_IMODE(info.st_mode) == 0o600

assert re.fullmatch(
    r"[0-9a-f]{64}",
    token.read_text().strip()
)

original = control.read_text()

marker = "    return env\n"

addition = '''    # Load only the private local dashboard credential.
    token_path = ROOT / "secrets/dashboard.token"
    import stat
    import re

    fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW)

    with os.fdopen(fd, "r") as handle:
        info = os.fstat(handle.fileno())

        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise RuntimeError("Unsafe dashboard token file")

        token = handle.read(128).strip()

    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise RuntimeError("Invalid dashboard token")

    env["AIFT_DASHBOARD_TOKEN"] = token
    return env
'''

if "env[\"AIFT_DASHBOARD_TOKEN\"]" not in original:

    assert original.count(marker) == 1

    revised = original.replace(marker, addition, 1)

    compile(revised, str(control), "exec")

    (out / "controller-backup.py").write_text(original)

    temp = control.with_suffix(".auth-new")
    temp.write_text(revised)
    temp.chmod(0o700)
    os.replace(temp, control)

print("Private credential loading: CONFIGURED")

PY

echo "========== RESTART MANAGED DASHBOARD =========="

python3 -B "$CONTROL" stop
python3 -B "$CONTROL" start

echo "========== VERIFY AUTHENTICATION =========="

python3 -B - "$ROOT" "$OUT" <<'PY'
import http.client
import json
import sys

from pathlib import Path
from http.cookies import SimpleCookie

root, out = map(Path, sys.argv[1:])

token = (
    root / "secrets/dashboard.token"
).read_text().strip()

def request(method, path, headers=None, payload=None):

    conn = http.client.HTTPConnection(
        "127.0.0.1", 3000, timeout=10
    )

    headers = dict(headers or {})

    try:

        if payload is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(payload)

        conn.request(method, path, payload, headers)

        response = conn.getresponse()

        status = response.status
        response_headers = dict(response.getheaders())
        body = response.read(262144)

        return status, response_headers, body

    finally:
        conn.close()

checks = {}

def verify(name, actual, expected):
    checks[name] = {
        "status": "PASS" if actual == expected else "FAIL",
        "observed": actual,
        "expected": expected
    }

    print(name + ":", checks[name]["status"])

status, _, body = request("GET", "/api/health")

verify("Health endpoint", status, 200)

health = json.loads(body)

verify(
    "Dashboard credential configured",
    next(
        c["status"] for c in health["checks"]
        if c["name"] == "Dashboard token"
    ),
    "healthy"
)

path = "/api/local-action-logs"

status, _, _ = request("GET", path)
verify("Unauthenticated private read rejected", status, 401)

status, _, _ = request(
    "GET", path,
    {"Authorization": "Bearer invalid-test-token"}
)

verify("Incorrect token rejected", status, 401)

status, _, _ = request(
    "GET", path,
    {"Authorization": "Bearer " + token}
)

verify("Authenticated private read", status, 200)

status, _, _ = request(
    "POST", "/api/rebuild",
    payload={}
)

verify("Unauthenticated mutation rejected", status, 401)

status, _, _ = request(
    "POST", "/api/session",
    payload={"token": "invalid-test-token"}
)

verify("Invalid browser login rejected", status, 401)

status, headers, _ = request(
    "POST", "/api/session",
    payload={"token": token}
)

verify("Browser login", status, 200)

if status == 200:

    cookie = SimpleCookie()
    cookie.load(headers.get("set-cookie", ""))

    session = cookie.get("aift_dashboard_session")

    verify("Session cookie issued", session is not None, True)

    if session is not None:

        verify("HttpOnly cookie", bool(session["httponly"]), True)

        verify(
            "SameSite protection",
            session["samesite"].lower(),
            "strict"
        )

        status, _, _ = request(
            "GET", path,
            {"Cookie": session.key + "=" + session.value}
        )

        verify("Authenticated browser session", status, 200)

summary = {
    "status": "PASS" if all(
        c["status"] == "PASS" for c in checks.values()
    ) else "INCOMPLETE",
    "checks": checks,
    "public_exposure": False
}

(out / "authentication.json").write_text(
    json.dumps(summary, indent=2)
)

print("Authentication acceptance:", summary["status"])

sys.exit(0 if summary["status"] == "PASS" else 1)

PY

echo "========== SERVER STATUS =========="

python3 -B "$CONTROL" status

echo "Login: http://127.0.0.1:3000/login"
echo "Private token file: $ROOT/secrets/dashboard.token"
echo "Evidence: $OUT"
echo "No external access enabled."

