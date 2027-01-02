# shellcheck shell=bash
# shellcheck disable=SC2034  # shared variables are used by the scripts that source this file
# Shared helpers for running Mysterion (Hermes Agent profile "mysterion") on an
# Android phone in Termux, published through the Cloudflare Tunnel "mysterion".
# Sourced by setup.sh, start.sh, stop.sh, status.sh, sync.sh and boot.sh.
# No root, no systemd, no Google Cloud. Nothing here prints the tunnel token.

TERMUX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=pins.env
. "$TERMUX_DIR/pins.env"

MYST_HOME="${AIFT_MYST_HOME:-$HOME/.aift-mysterion}"
MYST_RUN="$MYST_HOME/run"
MYST_LOG="$MYST_HOME/logs"
MYST_BACKUP_DIR="$MYST_HOME/backups"
MYST_SRC="$MYST_HOME/hermes-agent"
MYST_WEBAPP_DIST="$MYST_HOME/webapp-dist"
MYST_ROLE_FILE="$MYST_HOME/role"
MYST_TOKEN_FILE="${AIFT_MYST_TOKEN_FILE:-$MYST_HOME/cloudflared.token}"
MYST_SYNC_CONF="$MYST_HOME/sync.conf"
HERMES_ROOT="$HOME/.hermes"
MYST_PROFILE_DIR="$HERMES_ROOT/profiles/mysterion"
WEBAPP_PORT=9120
PUBLIC_HOST="mysterion-agent.aifreedomtrust.com"

say() { printf '[mysterion] %s\n' "$*"; }
warn() { printf '[mysterion] WARNING: %s\n' "$*" >&2; }
die() { printf '[mysterion] BLOCKED: %s\n' "$*" >&2; exit 2; }

# Tests point this at a fake Termux prefix; on a phone it is the real one.
termux_prefix() { printf '%s' "${AIFT_MYST_TERMUX_PREFIX:-/data/data/com.termux/files/usr}"; }

require_termux() {
  local prefix
  prefix="$(termux_prefix)"
  if [ -z "${TERMUX_VERSION:-}" ] && [[ "${PREFIX:-}" != *com.termux/files/usr* ]]; then
    die "run this inside Termux on the Android phone (Termux from F-Droid or GitHub, not the Play Store)."
  fi
  if [ -n "${PREFIX:-}" ] && [ "$PREFIX" != "$prefix" ]; then
    die "unsupported Termux prefix; Hermes on Android needs the standard Termux from F-Droid or GitHub."
  fi
  local arch
  arch="$(uname -m)"
  [ "$arch" = "aarch64" ] || die "Hermes on Android supports aarch64 (arm64-v8a) only; this device reports $arch."
  if command -v getprop >/dev/null 2>&1; then
    local sdk
    sdk="$(getprop ro.build.version.sdk 2>/dev/null || true)"
    if [[ "$sdk" =~ ^[0-9]+$ ]] && ((sdk < 24)); then
      die "Android API $sdk is too old; Hermes on Android needs API 24 or newer."
    fi
  fi
  if [ "$(id -u)" = "0" ]; then
    die "run as the normal Termux user, not root."
  fi
}

ensure_dirs() {
  umask 077
  mkdir -p "$MYST_HOME" "$MYST_RUN" "$MYST_LOG" "$MYST_BACKUP_DIR"
  chmod 700 "$MYST_HOME" "$MYST_RUN" "$MYST_LOG" "$MYST_BACKUP_DIR"
}

read_role() {
  local role=primary
  if [ -f "$MYST_ROLE_FILE" ]; then
    role="$(tr -d '[:space:]' < "$MYST_ROLE_FILE")"
  fi
  case "$role" in
    primary|standby) ROLE="$role" ;;
    *) die "role file $MYST_ROLE_FILE must say primary or standby." ;;
  esac
}

# 0 when the pid in file $1 is alive and its command line contains $2.
pid_alive() {
  local file="$1" needle="$2" pid
  [ -f "$file" ] || return 1
  pid="$(cat "$file" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [ -r "/proc/$pid/cmdline" ]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qF -- "$needle" || return 1
  fi
  return 0
}

port_listening() {
  # bash /dev/tcp keeps this dependency-free. Loopback only.
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

file_mode() {
  stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null
}

# The token file must exist, be private, and be non-empty. Its content is never read into output.
check_token_file() {
  [ -f "$MYST_TOKEN_FILE" ] || return 1
  [ -s "$MYST_TOKEN_FILE" ] || return 1
  local mode
  mode="$(file_mode "$MYST_TOKEN_FILE")"
  [ "$mode" = "600" ] || return 2
  return 0
}

hermes_bin() {
  if [ -x "$MYST_SRC/venv/bin/hermes" ]; then
    printf '%s' "$MYST_SRC/venv/bin/hermes"
  elif command -v hermes >/dev/null 2>&1; then
    command -v hermes
  else
    return 1
  fi
}
