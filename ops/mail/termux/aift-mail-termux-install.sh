#!/usr/bin/env bash
# Installs the native (no Docker, no root) mail layer on Termux:
#   * pkg dependencies (curl, openssl-tool, coreutils, proot (DNS for Mox), Node 22+)
#   * the pinned Mox linux/arm64 binary, SHA-256 verified before it is ever run
#   * the 0600 secret files (values are never printed)
# Does NOT start anything, change DNS, send mail, or touch other apps.
#
# Usage: bash ops/mail/termux/aift-mail-termux-install.sh [--skip-pkg] [--from-file /path/to/mox]
#   --skip-pkg   do not run pkg (also the default when pkg is absent, e.g. non-Termux)
#   --from-file  use an already-downloaded Mox binary (still verified against the pin)
set -Eeuo pipefail

# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=mox-release.env
. "$AIFT_MAIL_TERMUX_DIR/mox-release.env"

skip_pkg=0
from_file=""
while [ $# -gt 0 ]; do
  case "$1" in
    --skip-pkg) skip_pkg=1 ;;
    --from-file) shift; from_file="${1:-}"; [ -n "$from_file" ] || die "--from-file needs a path" ;;
    -h | --help) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
  shift
done

say "Installing the Federation mail layer for node $AIFT_NODE_NAME"
say "Home: $AIFT_MAIL_HOME"

arch="$(uname -m)"
case "$arch" in
  aarch64 | arm64) ;;
  *) warn "CPU is $arch; the pinned Mox binary is linux/arm64 and will only run on an aarch64 (64-bit ARM) phone." ;;
esac

# --- packages -----------------------------------------------------------
if [ "$skip_pkg" -eq 0 ] && command -v pkg >/dev/null 2>&1; then
  say "Installing packages with pkg"
  pkg update -y
  pkg install -y curl openssl-tool coreutils termux-tools proot
  if command -v node >/dev/null 2>&1 && [ "$(node_major)" -ge 22 ]; then
    say "Keeping existing Node $(node --version)"
  else
    # nodejs-lts is Node 24 in the Termux repo on 2026-12-08 (nodejs is 26.x).
    pkg install -y nodejs-lts
  fi
else
  say "Skipping pkg step"
fi

command -v curl >/dev/null 2>&1 || die "curl is required"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required (pkg install coreutils)"
require_node
say "Node $(node --version) OK (>= 22)"

ensure_dirs

# --- verified Mox binary ----------------------------------------------------
verify_sha() {
  local file="$1" got
  got="$(sha256sum "$file" | cut -d' ' -f1)"
  [ "$got" = "$MOX_SHA256_LINUX_ARM64" ]
}

if [ -x "$AIFT_MOX_BIN" ] && verify_sha "$AIFT_MOX_BIN"; then
  say "Mox $MOX_VERSION already installed and verified at $AIFT_MOX_BIN"
else
  tmp="$(mktemp "$AIFT_MAIL_BIN_DIR/mox.download.XXXXXX")"
  trap 'rm -f "$tmp"' EXIT
  if [ -n "$from_file" ]; then
    [ -f "$from_file" ] || die "no such file: $from_file"
    cp "$from_file" "$tmp"
  else
    say "Downloading Mox $MOX_VERSION ($MOX_GO_VERSION, linux/arm64) from gobuilds.org"
    say "If this build is not cached yet, the server builds it first; that can take a few minutes."
    curl -fL --retry 3 --retry-delay 10 --max-time 900 -o "$tmp" "$MOX_URL" \
      || die "download failed; retry later, or build it elsewhere (see docs) and use --from-file"
  fi
  if verify_sha "$tmp"; then
    say "SHA-256 matches the pinned release (096f047e...)"
  else
    got="$(sha256sum "$tmp" | cut -d' ' -f1)"
    die "SHA-256 MISMATCH. expected $MOX_SHA256_LINUX_ARM64 got $got. Refusing to install."
  fi
  chmod 700 "$tmp"
  mv -f "$tmp" "$AIFT_MOX_BIN"
  trap - EXIT
fi

ver="$("$AIFT_MOX_BIN" version 2>&1 | head -n1 || true)"
case "$ver" in
  *"$MOX_VERSION"*) say "Mox runs: $ver" ;;
  *) warn "Mox binary did not report $MOX_VERSION (got: ${ver:-nothing}). Check the CPU architecture and Android restrictions." ;;
esac

# --- secrets (0600) ---------------------------------------------------------------
ensure_secrets

cat <<EOT

Install finished. Nothing is running. Next:
  bash ops/mail/termux/aift-mail-termux-preflight.sh        # tells you what this phone can do
  bash ops/mail/termux/aift-mail-termux-start.sh loopback   # start local-only mode
  bash ops/mail/termux/aift-mail-termux-loopback-test.sh    # prove Worker -> relay -> Mox end to end
EOT
