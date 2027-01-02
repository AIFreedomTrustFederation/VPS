#!/usr/bin/env bash
# Set up Mysterion on an Android phone in Termux. Idempotent; run as the normal Termux user.
#
#   bash ops/mysterion/termux/setup.sh [--role primary|standby] [--restore mysterion-state.tgz] [--force-restore] [--skip-webapp]
#
# Installs the Termux packages, Hermes Agent from source at the pinned release in
# pins.env, the pinned Webapp bundle, and cloudflared. Creates the "mysterion"
# profile if it is missing and turns on the Webapp on 127.0.0.1:9120 for the
# tunnel hostname. Optionally restores Mysterion's non-secret state from the
# backup tarball described in ../README.md. It never writes provider keys or
# tokens: run "hermes -p mysterion model" yourself afterwards, and put the tunnel token in
# ~/.aift-mysterion/cloudflared.token (mode 0600) yourself.
set -Eeuo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

ROLE="" RESTORE="" FORCE_RESTORE=0 SKIP_WEBAPP=0
while (($#)); do
  case "$1" in
    --role) ROLE="${2:-}"; shift 2 ;;
    --restore) RESTORE="${2:-}"; shift 2 ;;
    --force-restore) FORCE_RESTORE=1; shift ;;
    --skip-webapp) SKIP_WEBAPP=1; shift ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
if [ -n "$ROLE" ]; then
  case "$ROLE" in primary|standby) ;; *) die "--role must be primary or standby." ;; esac
fi
if [ -n "$RESTORE" ]; then
  [ -f "$RESTORE" ] || die "backup tarball not found: $RESTORE"
fi

require_termux
ensure_dirs

if [ -n "$ROLE" ]; then
  printf '%s\n' "$ROLE" > "$MYST_ROLE_FILE"
fi
if [ ! -f "$MYST_ROLE_FILE" ]; then
  printf 'primary\n' > "$MYST_ROLE_FILE"
fi
read_role; say "role: $ROLE"

# 1. Packages. apt first: a fresh Termux can have a libcurl/libssl skew that breaks
#    the curl binary pkg uses to pick a mirror (field report, hermes-agent PR #138739).
say "updating Termux packages"
apt update -y -o Dpkg::Options::=--force-confold >/dev/null || warn "apt update failed; continuing"
apt full-upgrade -y -o Dpkg::Options::=--force-confold >/dev/null || warn "apt full-upgrade failed; continuing"
say "installing packages (compilers are needed to build a few Python dependencies)"
pkg install -y git python clang rust make pkg-config libffi openssl openssl-tool binutils \
  cmake ninja patchelf libxml2 libxslt nodejs ripgrep ffmpeg libheif curl coreutils tar \
  openssh rsync cloudflared termux-api

# 2. Hermes from source, pinned.
if [ ! -d "$MYST_SRC/.git" ]; then
  say "cloning Hermes Agent"
  git clone -q "$HERMES_REPO" "$MYST_SRC"
fi
have="$(git -C "$MYST_SRC" rev-parse HEAD)"
if [ "$have" != "$HERMES_COMMIT" ]; then
  say "checking out Hermes $HERMES_TAG ($HERMES_COMMIT)"
  git -C "$MYST_SRC" fetch -q --tags origin
  git -C "$MYST_SRC" checkout -q --detach "$HERMES_COMMIT"
fi
have="$(git -C "$MYST_SRC" rev-parse HEAD)"
[ "$have" = "$HERMES_COMMIT" ] || die "Hermes checkout is $have, expected $HERMES_COMMIT."
tag_commit="$(git -C "$MYST_SRC" rev-parse "$HERMES_TAG^{commit}" 2>/dev/null || true)"
[ "$tag_commit" = "$HERMES_COMMIT" ] || die "tag $HERMES_TAG does not point at $HERMES_COMMIT."

# A Termux upgrade can move Python to a new minor version, which breaks the venv.
# The stamp records both the commit and the Python version, and the venv is
# rebuilt when its Python no longer matches the system one or cannot import Hermes.
py_ver="$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
# The venv's python is a link to the system one, so read the version it was built with.
venv_ver="$(sed -n 's/^version[[:space:]]*=[[:space:]]*\([0-9]*\.[0-9]*\).*/\1/p' "$MYST_SRC/venv/pyvenv.cfg" 2>/dev/null | head -n1 || true)"
if [ -n "$venv_ver" ] && [ "$venv_ver" != "$py_ver" ]; then
  say "Termux Python moved from $venv_ver to $py_ver; rebuilding the Python environment"
  python -m venv --clear --system-site-packages "$MYST_SRC/venv"
elif [ ! -x "$MYST_SRC/venv/bin/python" ]; then
  say "creating the Python environment"
  python -m venv --system-site-packages "$MYST_SRC/venv"
fi
stamp="$MYST_SRC/venv/.aift-installed-commit"
want_stamp="$HERMES_COMMIT python$py_ver"
if [ "$(cat "$stamp" 2>/dev/null || true)" != "$want_stamp" ] \
   || ! "$MYST_SRC/venv/bin/python" -c 'import hermes_cli' >/dev/null 2>&1; then
  say "installing Hermes $HERMES_TAG (this compiles Rust packages and can take a while)"
  (
    cd "$MYST_SRC"
    # shellcheck disable=SC1091
    . venv/bin/activate
    if command -v getprop >/dev/null 2>&1; then
      ANDROID_API_LEVEL="$(getprop ro.build.version.sdk)"
      export ANDROID_API_LEVEL
    fi
    # Faster Rust builds on a phone (pydantic-core otherwise uses fat LTO).
    export CARGO_PROFILE_RELEASE_LTO=off CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
    python -m pip install -q -U pip setuptools wheel
    python -m pip install -q -e '.[termux]'
  )
  printf '%s\n' "$want_stamp" > "$stamp"
else
  say "Hermes $HERMES_TAG already installed"
fi

link="$(termux_prefix)/bin/hermes"
if [ -e "$link" ] || [ -L "$link" ]; then
  if [ "$(readlink "$link" 2>/dev/null || true)" != "$MYST_SRC/venv/bin/hermes" ]; then
    warn "$link exists and is not this install; leaving it. Scripts call $MYST_SRC/venv/bin/hermes directly."
  fi
else
  ln -s "$MYST_SRC/venv/bin/hermes" "$link"
fi
"$MYST_SRC/venv/bin/hermes" --version || warn "hermes --version failed; run: hermes doctor"

# 3. Webapp bundle from the official image layer, verified by digest.
if ((SKIP_WEBAPP)); then
  warn "skipping the Webapp bundle; port $WEBAPP_PORT will not serve the Webapp until it is installed"
elif [ -f "$MYST_WEBAPP_DIST/index.html" ] && [ "$(cat "$MYST_WEBAPP_DIST/.aift-layer" 2>/dev/null || true)" = "$WEBAPP_LAYER_DIGEST" ]; then
  say "Webapp bundle already installed"
else
  say "downloading the pinned Webapp bundle layer"
  tmp="$(mktemp -d "$MYST_HOME/webapp.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT
  token="$(curl -fsSL "https://auth.docker.io/token?service=registry.docker.io&scope=repository:${WEBAPP_IMAGE_REPO}:pull" \
    | python -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
  curl -fsSL -H "Authorization: Bearer $token" -o "$tmp/layer.tgz" \
    "https://registry-1.docker.io/v2/${WEBAPP_IMAGE_REPO}/blobs/${WEBAPP_LAYER_DIGEST}"
  unset token
  got="sha256:$(sha256sum "$tmp/layer.tgz" | cut -d' ' -f1)"
  [ "$got" = "$WEBAPP_LAYER_DIGEST" ] || die "Webapp layer digest mismatch ($got); nothing installed."
  mkdir -p "$tmp/x"
  tar xzf "$tmp/layer.tgz" -C "$tmp/x" "$WEBAPP_LAYER_PREFIX"
  [ -f "$tmp/x/$WEBAPP_LAYER_PREFIX/index.html" ] || die "Webapp layer has no index.html."
  rm -rf "$MYST_WEBAPP_DIST.new"
  mv "$tmp/x/$WEBAPP_LAYER_PREFIX" "$MYST_WEBAPP_DIST.new"
  printf '%s\n' "$WEBAPP_LAYER_DIGEST" > "$MYST_WEBAPP_DIST.new/.aift-layer"
  rm -rf "$MYST_WEBAPP_DIST"
  mv "$MYST_WEBAPP_DIST.new" "$MYST_WEBAPP_DIST"
  rm -rf "$tmp"
  trap - EXIT
  say "Webapp bundle installed in $MYST_WEBAPP_DIST"
fi

# 4. Profile and Webapp settings. No secrets are written.
HERMES="$MYST_SRC/venv/bin/hermes"
if [ ! -d "$MYST_PROFILE_DIR" ]; then
  say "creating the mysterion profile"
  "$HERMES" profile create mysterion --description "Mysterion, AI Freedom Trust Federation" \
    || warn "could not create the profile; create it with: hermes profile create mysterion"
fi

if [ -n "$RESTORE" ]; then
  args=(--backup "$RESTORE" --home "$HOME" --aside "$MYST_HOME/before-restore")
  ((FORCE_RESTORE)) && args+=(--force)
  python "$HERE/restore_backup.py" "${args[@]}"
fi

python "$HERE/configure_webapp.py" --config "$HERMES_ROOT/config.yaml" --host "$PUBLIC_HOST" --port "$WEBAPP_PORT"

if [ ! -f "$MYST_TOKEN_FILE" ]; then
  say "tunnel token not present yet: copy it from the Cloudflare dashboard (Networking > Tunnels > mysterion)"
  say "into $MYST_TOKEN_FILE and run: chmod 600 $MYST_TOKEN_FILE"
fi
say "setup finished. Next: hermes -p mysterion model   (choose Mysterion's model provider and sign in), then: bash $HERE/start.sh"
