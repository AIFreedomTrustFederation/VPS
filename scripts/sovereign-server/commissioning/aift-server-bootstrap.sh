#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

REPO="$HOME/AIFT-Federation/repos/VPS"
ROOT="$HOME/.local/share/aift-server"

SHA="ebc2ff6654a8c9c662bb40aafb264bc622b12ff2"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RELEASE="$ROOT/releases/$STAMP"
OUT="$ROOT/evidence/$STAMP"
APP="$RELEASE/apps/aift-dashboard"
PORT=3000

echo "========== AIFT SOVEREIGN SERVER =========="

for cmd in git node npm python3 curl tar; do
    command -v "$cmd" >/dev/null || {
        echo "Missing dependency: $cmd"
        exit 1
    }
done

export GIT_OPTIONAL_LOCKS=0
export GIT_LFS_SKIP_SMUDGE=1

echo "========== SOURCE VERIFICATION =========="

[[ "$(git -C "$REPO" rev-parse HEAD)" == "$SHA" ]]
[[ -z "$(git -C "$REPO" status --porcelain)" ]]

echo "VPS source: $SHA"

echo "========== HOST PREFLIGHT =========="

node --version
npm --version
python3 --version
uname -sm
df -h "$HOME"

python3 - "$HOME" "$PORT" <<'PY'
import shutil
import socket
import sys

free = shutil.disk_usage(sys.argv[1]).free

print("Free GiB:", round(free / 1024**3, 2))

if free < 3 * 1024**3:
    raise SystemExit("Insufficient installation space")

with socket.socket() as sock:
    try:
        sock.bind(("127.0.0.1", int(sys.argv[2])))
    except OSError:
        raise SystemExit("Dashboard port unavailable")

print("Dashboard port available")

PY

echo "========== PRIVATE SERVER DIRECTORIES =========="

mkdir -p \
    "$RELEASE" \
    "$OUT" \
    "$ROOT/registry" \
    "$ROOT/logs" \
    "$ROOT/storage" \
    "$ROOT/backups" \
    "$ROOT/secrets/users" \
    "$ROOT/build-home" \
    "$ROOT/cache/npm" \
    "$ROOT/tmp"

chmod 700 "$ROOT" "$ROOT/secrets"

echo "========== EXTRACT VERIFIED DASHBOARD =========="

git -C "$REPO" archive "$SHA" apps/aift-dashboard |
    tar \
      --exclude='*/node_modules' \
      --exclude='*/.next' \
      --exclude='*/.env*' \
      --exclude='*.pem' \
      --exclude='*.key' \
      -xf - -C "$RELEASE"

cd "$APP"

[[ -f package.json ]]
[[ -f package-lock.json ]]
[[ ! -e node_modules ]]
[[ ! -e .next ]]

echo "Clean dashboard source extracted."

echo "========== INITIALIZE LOCAL REGISTRIES =========="

# Empty registries only. Do not manufacture online
# nodes or successful deployment records.

for name in apps nodes templates builds deployments; do

    file="$ROOT/registry/$name.yml"

    if [[ ! -e "$file" ]]; then
        printf '%s: {}\n' "$name" > "$file"
        chmod 600 "$file"
    fi

done

echo "========== ISOLATED EXECUTION ENVIRONMENT =========="

SERVER_ENV=(
    env -i
    HOME="$ROOT/build-home"
    PATH="$PATH"
    PREFIX="${PREFIX:-/usr}"
    LANG=C.UTF-8
    TMPDIR="$ROOT/tmp"
    NEXT_TELEMETRY_DISABLED=1
    AIFT_ENABLE_LOCAL_EXEC_ROUTES=0
    AIFT_COMMIT_SHA="$SHA"
    AIFT_REGISTRY_PATH="$ROOT/registry/apps.yml"
    AIFT_NODES_PATH="$ROOT/registry/nodes.yml"
    AIFT_TEMPLATES_PATH="$ROOT/registry/templates.yml"
    AIFT_BUILDS_PATH="$ROOT/registry/builds.yml"
    AIFT_DEPLOYMENTS_PATH="$ROOT/registry/deployments.yml"
    AIFT_LOG_PATH="$ROOT/logs"
    AIFT_USER_SECRETS_PATH="$ROOT/secrets/users"
)

for name in LD_PRELOAD LD_LIBRARY_PATH \
    ANDROID_ROOT ANDROID_DATA SSL_CERT_FILE; do

    if [[ -v "$name" ]]; then
        SERVER_ENV+=("$name=${!name}")
    fi

done

echo "========== INSTALL LOCKED DEPENDENCIES =========="

if ! "${SERVER_ENV[@]}" \
    npm_config_cache="$ROOT/cache/npm" \
    npm ci --ignore-scripts --no-audit --no-fund \
    >"$OUT/install.log" 2>&1; then

    echo "Dependency installation failed."
    echo "Inspect: $OUT/install.log"
    exit 2

fi

echo "Dependency installation: PASS"

echo "========== BUILD PRODUCTION DASHBOARD =========="

if ! "${SERVER_ENV[@]}" \
    NODE_OPTIONS="--max-old-space-size=2048" \
    npm run build \
    >"$OUT/build.log" 2>&1; then

    echo "Production build failed."
    echo "Inspect: $OUT/build.log"
    exit 3

fi

echo "Production build: PASS"

STANDALONE="$APP/.next/standalone"

[[ -f "$STANDALONE/server.js" ]]

mkdir -p "$STANDALONE/.next/static"

cp -a "$APP/.next/static/." \
    "$STANDALONE/.next/static/"

if [[ -d "$APP/public" ]]; then
    mkdir -p "$STANDALONE/public"
    cp -a "$APP/public/." "$STANDALONE/public/"
fi

echo "========== VERIFY ORIGINAL SOURCE =========="

[[ "$(git -C "$REPO" rev-parse HEAD)" == "$SHA" ]]
[[ -z "$(git -C "$REPO" status --porcelain)" ]]

echo "Canonical repository unchanged."

echo "========== START LOCAL SERVER =========="

cd "$STANDALONE"

"${SERVER_ENV[@]}" \
    NODE_ENV=production \
    HOSTNAME=127.0.0.1 \
    PORT="$PORT" \
    node server.js >"$OUT/server.log" 2>&1 &

PID=$!

cleanup() {
    kill "$PID" 2>/dev/null || true
    wait "$PID" 2>/dev/null || true
    echo "Local dashboard stopped."
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

READY=0

for attempt in $(seq 1 30); do

    kill -0 "$PID" 2>/dev/null || {
        echo "Server exited."
        echo "Inspect: $OUT/server.log"
        exit 4
    }

    if curl --noproxy '*' -fsS \
        --max-time 3 \
        "http://127.0.0.1:$PORT/api/health" \
        >"$OUT/health.json" 2>/dev/null; then

        READY=1
        break

    fi

    sleep 2

done

[[ "$READY" -eq 1 ]] || {
    echo "Server health check failed."
    exit 5
}

echo "========== VERIFY RUNNING SERVER =========="

python3 - "$OUT/health.json" "$SHA" <<'PY'
import json
import sys

with open(sys.argv[1]) as f:
    data = json.load(f)

assert data["commit"] == sys.argv[2]
assert data["ok"] is True
assert data["status"] in ("healthy", "warning")

print("Exact deployed source: PASS")
print("Dashboard health:", data["status"])

for check in data["checks"]:
    print(check["name"] + ": " + check["status"])

PY

echo "========== VERIFY DASHBOARD PAGE =========="

curl --noproxy '*' -fsS \
    --max-time 15 \
    -o /dev/null \
    "http://127.0.0.1:$PORT/"

echo "Dashboard page: PASS"

echo "========== LOCAL SERVER ONLINE =========="

echo "AIFT Sovereign Server"
echo "Node: sacramento-node-001"
echo "URL: http://127.0.0.1:$PORT"
echo "Source: $SHA"
echo "Evidence: $OUT"
echo "Public exposure: NOT ENABLED"
echo "Local execution routes: DISABLED"
echo "Production credentials: NOT LOADED"
echo "Press Ctrl+C to stop the local server."

wait "$PID"

