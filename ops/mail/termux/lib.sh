# shellcheck shell=bash disable=SC2034
# Shared helpers for the Termux bring-up of the Federation mail layer.
# Sourced by the aift-mail-termux-*.sh scripts. No Docker, no root.
# Paths follow the VPS runtime contract: AIFT_HOME is ~/.aift-<node-name>.

AIFT_MAIL_TERMUX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIFT_MAIL_REPO_ROOT="$(cd "$AIFT_MAIL_TERMUX_DIR/../../.." && pwd)"

AIFT_NODE_NAME="${NODE_NAME:-sacramento-node-001}"
AIFT_MAIL_HOME="${AIFT_MAIL_HOME:-$HOME/.aift-$AIFT_NODE_NAME/mail}"
AIFT_MAIL_BIN_DIR="$AIFT_MAIL_HOME/bin"
AIFT_MAIL_SECRETS_DIR="$AIFT_MAIL_HOME/secrets"
AIFT_MAIL_LOG_DIR="$AIFT_MAIL_HOME/logs"
AIFT_MAIL_RUN_DIR="$AIFT_MAIL_HOME/run"
AIFT_MAIL_RELAY_STATE_DIR="$AIFT_MAIL_HOME/relay-state"
AIFT_MAIL_LOOPBACK_DIR="$AIFT_MAIL_HOME/loopback"
AIFT_MAIL_LIVE_DIR="$AIFT_MAIL_HOME/live"
AIFT_MAIL_PREFLIGHT_FILE="$AIFT_MAIL_HOME/preflight.json"
AIFT_MOX_BIN="${AIFT_MOX_BIN:-$AIFT_MAIL_BIN_DIR/mox}"

# Same values the gateway Worker uses (EMAIL_FROM, EMAIL_PUBLIC_BASE_URL).
AIFT_MAIL_FROM="${AIFT_MAIL_FROM:-AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>}"
AIFT_MAIL_PUBLIC_BASE_URL="${AIFT_MAIL_PUBLIC_BASE_URL:-https://booksmith.aifreedomtrust.com}"
AIFT_MOX_WEBAPI_LOGIN="${AIFT_MOX_WEBAPI_LOGIN:-no-reply@mail.aifreedomtrust.com}"
# Loopback mode sends as no-reply@localhost: Mox's local test mode exempts only the
# domain "localhost" from its DNS check of the sender domain, so this is what lets
# the whole path run with no internet and no DNS records.
AIFT_MAIL_LOOPBACK_FROM="${AIFT_MAIL_LOOPBACK_FROM:-AI Freedom Trust Federation <no-reply@localhost>}"

# High, unprivileged ports only: Android cannot bind below 1024 without root.
AIFT_RELAY_PORT="${AIFT_RELAY_PORT:-8787}"
AIFT_MOX_HTTP_PORT="${AIFT_MOX_HTTP_PORT:-1080}"
AIFT_MOX_METRICS_PORT="${AIFT_MOX_METRICS_PORT:-1081}"
AIFT_MOX_SMTP_PORT="${AIFT_MOX_SMTP_PORT:-1025}"
AIFT_IMAP_PORT="${AIFT_IMAP_PORT:-1993}"   # private IMAPS; 993 is the production default on a real host
AIFT_INCOMING_SINK_PORT="${AIFT_INCOMING_SINK_PORT:-8789}"

say() { printf '\n[AIFT mail] %s\n' "$*"; }
warn() { printf '[AIFT mail] WARNING: %s\n' "$*" >&2; }
die() { printf '[AIFT mail] ERROR: %s\n' "$*" >&2; exit 1; }

# Secrets are created as files (0600, directory 0700) and are never printed.
secret_path() { printf '%s/%s' "$AIFT_MAIL_SECRETS_DIR" "$1"; }

ensure_dirs() {
  umask 077
  mkdir -p "$AIFT_MAIL_HOME" "$AIFT_MAIL_BIN_DIR" "$AIFT_MAIL_SECRETS_DIR" \
    "$AIFT_MAIL_LOG_DIR" "$AIFT_MAIL_RUN_DIR" "$AIFT_MAIL_RELAY_STATE_DIR"
  chmod 700 "$AIFT_MAIL_HOME" "$AIFT_MAIL_BIN_DIR" "$AIFT_MAIL_SECRETS_DIR" "$AIFT_MAIL_RELAY_STATE_DIR" \
    "$AIFT_MAIL_LOG_DIR" "$AIFT_MAIL_RUN_DIR"
}

random_hex32() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
    echo
  fi
}

make_secret() {
  local path
  path="$(secret_path "$1")"
  if [ -e "$path" ]; then
    chmod 600 "$path"
    return 0
  fi
  ( umask 077; random_hex32 >"$path" )
  chmod 600 "$path"
  say "created secret file $1 (0600); value not shown"
}

ensure_secrets() {
  ensure_dirs
  local name
  for name in relay-hmac-secret relay-hash-key mox-webhook-token \
    mox-webapi-password mox-mailbox-password mox-incoming-token fiam-imap-password; do
    make_secret "$name"
  done
}

node_major() {
  node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0
}

require_node() {
  command -v node >/dev/null 2>&1 || die "node not found (run aift-mail-termux-install.sh)"
  [ "$(node_major)" -ge 22 ] || die "Node 22+ required, found $(node --version)"
}

require_mox() {
  [ -x "$AIFT_MOX_BIN" ] || die "Mox binary not found at $AIFT_MOX_BIN (run aift-mail-termux-install.sh)"
}

pid_file() { printf '%s/%s.pid' "$AIFT_MAIL_RUN_DIR" "$1"; }

is_running() {
  local pf pid
  pf="$(pid_file "$1")"
  [ -f "$pf" ] || return 1
  pid="$(cat "$pf" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

# Wait until a URL answers 200 (loopback only), up to $2 seconds.
wait_for_http() {
  local url="$1" tries="${2:-30}" i
  for ((i = 0; i < tries; i++)); do
    if [ "$(curl -s -o /dev/null -m 2 -w '%{http_code}' "$url" 2>/dev/null)" = "200" ]; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# Keep each log under ~5 MB: rotate once at start. Relay logs hold no bodies,
# Mox is run at "info" level.
rotate_log() {
  local f="$1"
  if [ -f "$f" ] && [ "$(wc -c <"$f")" -gt 5242880 ]; then
    mv -f "$f" "$f.1"
  fi
}

# --- platform and ELF helpers ---------------------------------------------------
# Termux/Android: `uname -o` says Android; $PREFIX is .../com.termux/files/usr.
is_android() {
  [ "$(uname -o 2>/dev/null || true)" = Android ] && return 0
  case "${PREFIX:-}" in *com.termux*) return 0 ;; esac
  return 1
}

# ELF e_type of a file: DYN (PIE), EXEC (non-PIE), OTHER, or NOT_ELF.
# Read straight from the header bytes, so no binutils/readelf is needed on the phone.
elf_type() {
  local f="$1" magic b0 b1 t
  [ -f "$f" ] || { echo NOT_ELF; return 0; }
  magic="$(od -An -tx1 -N4 "$f" 2>/dev/null | tr -d ' \n')"
  [ "$magic" = 7f454c46 ] || { echo NOT_ELF; return 0; }
  # e_type is a 2-byte field at offset 16; aarch64 and x86_64 are little-endian.
  b0="$(od -An -tu1 -j16 -N1 "$f" | tr -d ' \n')"
  b1="$(od -An -tu1 -j17 -N1 "$f" | tr -d ' \n')"
  if [ "$(od -An -tu1 -j5 -N1 "$f" | tr -d ' \n')" = 2 ]; then t=$((b1 + b0 * 256)); else t=$((b0 + b1 * 256)); fi
  case "$t" in
    2) echo EXEC ;;
    3) echo DYN ;;
    *) echo OTHER ;;
  esac
}

# Program interpreter path (PT_INTERP), or empty for a static binary.
# Only the first 64 KiB is scanned; program headers and .interp sit at the start.
elf_interp() {
  local f="$1"
  [ -f "$f" ] || return 0
  head -c 65536 "$f" | grep -aoE '/(system/bin/linker64|(lib|lib64)/ld-[a-z0-9_.-]+\.so\.[0-9])' | head -n1 || true
}

# Remove a temporary Go build directory (GOPATH of the on-device Mox build).
# Go's module cache is read-only, so a plain `rm -rf` prints thousands of
# "Permission denied" lines. `go clean -modcache` knows how to remove it; then
# make everything writable and delete the rest. Quiet; never fails the caller.
remove_gobuild_dir() {
  local d="$1"
  [ -n "$d" ] && [ -d "$d" ] || return 0
  case "$d" in
    "$AIFT_MAIL_BIN_DIR"/gobuild.*) ;;
    *) return 0 ;;   # only ever touch our own gobuild.* folders
  esac
  if [ -d "$d/pkg/mod" ] && command -v go >/dev/null 2>&1; then
    GOMODCACHE="$d/pkg/mod" go clean -modcache >/dev/null 2>&1 || true
  fi
  chmod -R u+w "$d" 2>/dev/null || true
  rm -rf "$d" 2>/dev/null || true
  if [ -e "$d" ]; then
    warn "could not fully remove $d; remove it by hand: chmod -R u+w '$d' && rm -rf '$d'"
  fi
  return 0
}

# Remove gobuild.* folders left behind by earlier (interrupted) installs.
cleanup_stale_gobuild_dirs() {
  local d n=0
  for d in "$AIFT_MAIL_BIN_DIR"/gobuild.*; do
    [ -d "$d" ] || continue
    remove_gobuild_dir "$d"
    n=$((n + 1))
  done
  [ "$n" -gt 0 ] && say "Removed $n leftover Go build folder(s) from earlier installs"
  return 0
}

# --- Android phantom-process limit (read-only check) ------------------------------
# One line for status/preflight. Only talks to a running adb server that already has
# a connected device; it never starts adb, pairs, or changes anything.
# "unknown - run android-unlock" when adb is missing or not connected.
phantom_limit_line() {
  local v=""
  if ! command -v adb >/dev/null 2>&1; then
    echo "phantom limit: unknown - run android-unlock (adb not installed)"
    return 0
  fi
  if ! _adb_ro devices 2>/dev/null | awk 'NR > 1 && $2 == "device" { f = 1 } END { exit !f }'; then
    echo "phantom limit: unknown - run android-unlock (adb not connected)"
    return 0
  fi
  v="$(_adb_ro shell /system/bin/device_config get activity_manager max_phantom_processes 2>/dev/null | tr -d '\r[:space:]' || true)"
  if ! [[ "$v" =~ ^[0-9]+$ ]]; then
    v="$(_adb_ro shell dumpsys activity settings 2>/dev/null | tr -d '\r' \
      | sed -n 's/.*max_phantom_processes=\([0-9][0-9]*\).*/\1/p' | head -n1 || true)"
  fi
  if [ "$v" = 2147483647 ]; then
    echo "phantom limit: raised (max_phantom_processes = 2147483647)"
  elif [[ "$v" =~ ^[0-9]+$ ]]; then
    echo "phantom limit: $v (Android default is 32) - run android-unlock"
  else
    echo "phantom limit: unknown - run android-unlock (could not read it)"
  fi
  return 0
}

_adb_ro() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "${AIFT_ADB_TIMEOUT:-10}" adb "$@"
  else
    adb "$@"
  fi
}
