#!/usr/bin/env bash
# Installs the native (no Docker, no root) mail layer on Termux:
#   * pkg dependencies (curl, openssl-tool, coreutils, proot (DNS for Mox), Node 22+)
#   * Mox v0.0.17: on Android, built from source on the device (GOOS=android,
#     -buildmode=pie; must be ELF DYN and report v0.0.17); elsewhere the pinned
#     linux/arm64 binary, SHA-256 verified before it is ever run
#   * re-runnable: existing secrets are kept, a bad Mox binary is replaced
#   * the 0600 secret files (values are never printed)
# Does NOT start anything, change DNS, send mail, or touch other apps.
#
# Usage: bash ops/mail/termux/aift-mail-termux-install.sh [--skip-pkg] [--from-file /path/to/mox]
#   --skip-pkg   do not run pkg (also the default when pkg is absent, e.g. non-Termux)
#   --from-file  use an already-downloaded Mox binary (still verified against the pin;
#                ignored on Android, which always builds from source)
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
  *) is_android && die "CPU is $arch; this bring-up builds Mox for aarch64 (64-bit ARM) phones only."
     warn "CPU is $arch; the pinned Mox binary is linux/arm64 and will only run on an aarch64 (64-bit ARM) phone." ;;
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
cleanup_stale_gobuild_dirs

# --- Mox binary -----------------------------------------------------------------
verify_sha() {
  local file="$1" got
  got="$(sha256sum "$file" | cut -d' ' -f1)"
  [ "$got" = "$MOX_SHA256_LINUX_ARM64" ]
}

mox_reports_version() {
  local out
  out="$("$1" version 2>&1 | head -n1 || true)"
  case "$out" in *"$MOX_VERSION"*) return 0 ;; esac
  printf '%s' "$out"
  return 1
}

# Android only runs position-independent executables (ELF type DYN). The official
# gobuilds linux/arm64 binary is a static non-PIE ET_EXEC (e_type 2), which the
# Android linker rejects: "has unexpected e_type: 2". It also asks for the Linux
# loader /lib/ld-linux-aarch64.so.1. So on Android we build Mox on the device with
# GOOS=android and -buildmode=pie, which gives DYN + /system/bin/linker64.
android_binary_ok() {
  local f="$1" t interp
  [ -x "$f" ] || return 1
  t="$(elf_type "$f")"
  interp="$(elf_interp "$f")"
  [ "$t" = DYN ] || return 1
  case "$interp" in "" | /system/bin/linker64) ;; *) return 1 ;; esac
  mox_reports_version "$f" >/dev/null || return 1
}

build_mox_android() {
  local gp built t interp ver
  if ! command -v go >/dev/null 2>&1; then
    if [ "$skip_pkg" -eq 0 ] && command -v pkg >/dev/null 2>&1; then
      say "Installing the Go compiler (pkg install golang)"
      pkg install -y golang
    fi
  fi
  command -v go >/dev/null 2>&1 || die "go is required to build Mox on Android (pkg install golang)"
  say "Go compiler: $(go version)"
  say "Building Mox $MOX_VERSION from source for Android/arm64 (PIE). This downloads the module and its dependencies (a few hundred MB) and compiles them; expect roughly 2-10 minutes on a phone."
  gp="$(mktemp -d "$AIFT_MAIL_BIN_DIR/gobuild.XXXXXX")"
  # GOSUMDB/GOPROXY are left at Go's defaults (sum.golang.org, proxy.golang.org),
  # so module downloads are checked against the public checksum database.
  # GOBIN must be unset: go refuses to install cross-compiled binaries into GOBIN.
  if ! env -u GOBIN GOPATH="$gp" GOOS=android GOARCH=arm64 CGO_ENABLED=0 \
      GOFLAGS="${GOFLAGS:+$GOFLAGS }-trimpath" \
      go install -buildmode=pie "github.com/mjl-/mox@$MOX_VERSION"; then
    remove_gobuild_dir "$gp"
    die "building Mox from source failed (see the go output above)"
  fi
  built=""
  for c in "$gp/bin/mox" "$gp/bin/android_arm64/mox"; do
    [ -f "$c" ] && { built="$c"; break; }
  done
  [ -n "$built" ] || { remove_gobuild_dir "$gp"; die "go install finished but no mox binary was produced"; }

  t="$(elf_type "$built")"
  interp="$(elf_interp "$built")"
  say "Built binary ELF type: $t (need DYN = PIE); interpreter: ${interp:-none}"
  if [ "$t" != DYN ]; then
    remove_gobuild_dir "$gp"
    die "built Mox is $t, not DYN (PIE). Android cannot run it. Refusing to install."
  fi
  case "$interp" in
    "" | /system/bin/linker64) ;;
    *)
      remove_gobuild_dir "$gp"
      die "built Mox asks for the loader '$interp', which Android does not have (GOOS was not android). Refusing to install."
      ;;
  esac
  chmod 700 "$built"
  if ver="$(mox_reports_version "$built")"; then
    say "Mox runs: $("$built" version 2>&1 | head -n1)"
  else
    remove_gobuild_dir "$gp"
    die "built Mox did not report $MOX_VERSION (got: ${ver:-nothing}). Refusing to install."
  fi
  mv -f "$built" "$AIFT_MOX_BIN"
  remove_gobuild_dir "$gp"
  printf '%s\n' "source-build GOOS=android GOARCH=arm64 -buildmode=pie $(go version | cut -d' ' -f3) sha256=$(sha256sum "$AIFT_MOX_BIN" | cut -d' ' -f1)" >"$AIFT_MAIL_BIN_DIR/mox.origin"
  chmod 600 "$AIFT_MAIL_BIN_DIR/mox.origin"
}

download_mox_pinned() {
  local tmp got
  tmp="$(mktemp "$AIFT_MAIL_BIN_DIR/mox.download.XXXXXX")"
  if [ -n "$from_file" ]; then
    [ -f "$from_file" ] || { rm -f "$tmp"; die "no such file: $from_file"; }
    cp "$from_file" "$tmp"
  else
    say "Downloading Mox $MOX_VERSION ($MOX_GO_VERSION, linux/arm64) from gobuilds.org"
    say "If this build is not cached yet, the server builds it first; that can take a few minutes."
    curl -fL --retry 3 --retry-delay 10 --max-time 900 -o "$tmp" "$MOX_URL" \
      || { rm -f "$tmp"; die "download failed; retry later, or build it elsewhere (see docs) and use --from-file"; }
  fi
  if verify_sha "$tmp"; then
    say "SHA-256 matches the pinned release (096f047e...)"
  else
    got="$(sha256sum "$tmp" | cut -d' ' -f1)"
    rm -f "$tmp"
    die "SHA-256 MISMATCH. expected $MOX_SHA256_LINUX_ARM64 got $got. Refusing to install."
  fi
  chmod 700 "$tmp"
  mv -f "$tmp" "$AIFT_MOX_BIN"
}

if is_android; then
  say "Android/Termux detected: Mox is built from source on the device (the official linux/arm64 binary is non-PIE and Android refuses it)"
  if [ -n "$from_file" ]; then
    warn "--from-file is ignored on Android: only a device source build is accepted there"
  fi
  if android_binary_ok "$AIFT_MOX_BIN"; then
    say "Mox $MOX_VERSION already installed, PIE, and running: $("$AIFT_MOX_BIN" version 2>&1 | head -n1)"
  else
    if [ -e "$AIFT_MOX_BIN" ]; then
      say "Replacing the existing Mox binary (ELF type $(elf_type "$AIFT_MOX_BIN"), interpreter $(elf_interp "$AIFT_MOX_BIN"))"
      [ -f "$AIFT_MAIL_BIN_DIR/mox.origin" ] || printf 'replaced-binary sha256=%s\n' "$(sha256sum "$AIFT_MOX_BIN" | cut -d' ' -f1)" >"$AIFT_MAIL_BIN_DIR/mox.replaced"
    fi
    build_mox_android
  fi
else
  if [ -x "$AIFT_MOX_BIN" ] && verify_sha "$AIFT_MOX_BIN"; then
    say "Mox $MOX_VERSION already installed and verified at $AIFT_MOX_BIN"
  else
    download_mox_pinned
  fi
  ver="$("$AIFT_MOX_BIN" version 2>&1 | head -n1 || true)"
  case "$ver" in
    *"$MOX_VERSION"*) say "Mox runs: $ver" ;;
    *) warn "Mox binary did not report $MOX_VERSION (got: ${ver:-nothing}). Check the CPU architecture." ;;
  esac
fi

# --- secrets (0600) ---------------------------------------------------------------
ensure_secrets

cat <<EOT

Install finished. Nothing is running. Next:
  bash ops/mail/termux/aift-mail-termux-preflight.sh        # tells you what this phone can do
  bash ops/mail/termux/aift-mail-termux-start.sh loopback   # start local-only mode
  bash ops/mail/termux/aift-mail-termux-loopback-test.sh    # prove Worker -> relay -> Mox end to end
EOT
