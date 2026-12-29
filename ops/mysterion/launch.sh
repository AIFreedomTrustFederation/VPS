#!/usr/bin/env bash
# Run Mysterion's commissioning script on a Federation host, with no Google Cloud.
#
# Replaces the Cloud Shell branch of aift-mysterion-genesis.sh, which picked a
# Compute Engine VM with gcloud. Here the target is an Incus instance on a
# machine the Federation controls, or any Linux host reachable over SSH.
#
#   launch.sh --target incus:mysterion --script ./aift-mysterion-genesis.sh --sha256 <hex>
#   launch.sh --target ssh:mysterion@host --script ./aift-mysterion-genesis.sh --sha256 <hex>
#
# The script must match the given SHA-256 before anything is copied, so a
# changed or swapped file never runs. The report comes back to --report-dir and
# stays local; nothing is uploaded. --dry-run prints the commands only.
# Exit status: the commissioning script's own, 2 for refused input, or 3 when
# commissioning finished but its report could not be brought back.
set -Eeuo pipefail
umask 077

usage() {
  sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}
die() { echo "BLOCKED: $*" >&2; exit 2; }

TARGET='' SCRIPT='' DIGEST='' USER_NAME=mysterion REPORT_DIR="${HOME:-.}/AIFT-reports" DRY=0
INCUS="${AIFT_INCUS:-incus}" SSH="${AIFT_SSH:-ssh}" SCP="${AIFT_SCP:-scp}"
while (($#)); do
  case "$1" in --dry-run|-h|--help) ;; --*) (($# >= 2)) || die "$1 needs a value." ;; *) die "unknown argument: $1" ;; esac
  case "$1" in
    --target) TARGET="${2:-}"; shift 2 ;;
    --script) SCRIPT="${2:-}"; shift 2 ;;
    --sha256) DIGEST="${2:-}"; shift 2 ;;
    --user) USER_NAME="${2:-}"; shift 2 ;;
    --report-dir) REPORT_DIR="${2:-}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage ;;
    *) die "unknown option: $1" ;;
  esac
done

[[ -n "$TARGET" && -n "$SCRIPT" && -n "$DIGEST" ]] || usage
[[ "$DIGEST" =~ ^[a-f0-9]{64}$ ]] || die '--sha256 must be 64 lowercase hex characters.'
[[ "$USER_NAME" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$USER_NAME" != root ]] || die 'user must be a regular account, not root.'
[[ -f "$SCRIPT" && ! -L "$SCRIPT" ]] || die 'script must be a regular file.'
# Absolute paths, so scp never reads a local name containing ':' as a host.
SCRIPT=$(realpath -- "$SCRIPT")
REPORT_DIR=$(realpath -m -- "$REPORT_DIR")
actual=$(sha256sum -- "$SCRIPT" | awk '{print $1}')
[[ "$actual" == "$DIGEST" ]] || die "script digest $actual does not match --sha256; nothing copied."

case "$TARGET" in
  incus:*) KIND=incus; DEST="${TARGET#incus:}"
    [[ "$DEST" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || die 'incus instance name is invalid.' ;;
  ssh:*) KIND=ssh; DEST="${TARGET#ssh:}"
    [[ "$DEST" =~ ^([a-z_][a-z0-9_-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9._-]{0,252}$ ]] || die 'ssh target must be user@host or a host alias.'
    [[ "$DEST" != root@* ]] || die 'ssh target must not be root.' ;;
  *) die 'target must be incus:<instance> or ssh:<user@host>.' ;;
esac

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
STAGE="aift-mysterion-$RUN_ID.sh"
REPORT_REL="AIFT-reports/AIFT-MYSTERION-GENESIS-$RUN_ID.txt"
ENV_PREFIX="AIFT_ON_VM=1 AIFT_RUN_ID=$RUN_ID"
TTY=(); [[ -t 0 && -t 1 ]] && TTY=(-t)

run() {
  printf '+'; printf ' %q' "$@"; printf '\n'
  ((DRY)) || "$@"
}

rc=0 got=0
if [[ "$KIND" == incus ]]; then
  if ((DRY)); then uid='<uid>' gid='<gid>' HOME_DIR="/home/$USER_NAME"; else
    entry=$("$INCUS" exec "$DEST" -- getent passwd "$USER_NAME") || die "user $USER_NAME not found in $DEST."
    IFS=: read -r _ _ uid gid _ HOME_DIR _ <<<"$entry"
    [[ "$uid" =~ ^[1-9][0-9]{2,8}$ && "$gid" =~ ^[0-9]{1,9}$ ]] || die 'unexpected uid or gid for the Mysterion user.'
    [[ "$HOME_DIR" =~ ^/[A-Za-z0-9._/-]+$ && "$HOME_DIR" != *..* ]] || die 'unexpected home directory for the Mysterion user.'
  fi
  run "$INCUS" file push --mode 0700 --uid "$uid" --gid "$gid" -- "$SCRIPT" "$DEST$HOME_DIR/$STAGE"
  # runuser does not open a logind session, so point at the lingering user manager.
  run "$INCUS" exec "$DEST" ${TTY[@]+"${TTY[@]}"} -- runuser -l "$USER_NAME" -c \
    "XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus $ENV_PREFIX bash \$HOME/$STAGE" || rc=$?
  run "$INCUS" exec "$DEST" -- rm -f -- "$HOME_DIR/$STAGE" || true
  ((DRY)) || mkdir -p -- "$REPORT_DIR"
  run "$INCUS" file pull -- "$DEST$HOME_DIR/$REPORT_REL" "$REPORT_DIR/" && got=1
else
  run "$SCP" -q -- "$SCRIPT" "$DEST:$STAGE"
  run "$SSH" ${TTY[@]+"${TTY[@]}"} -- "$DEST" "chmod 700 \$HOME/$STAGE && $ENV_PREFIX bash \$HOME/$STAGE; s=\$?; rm -f \$HOME/$STAGE; exit \$s" || rc=$?
  ((DRY)) || mkdir -p -- "$REPORT_DIR"
  run "$SCP" -q -- "$DEST:$REPORT_REL" "$REPORT_DIR/" && got=1
fi
((DRY)) && exit 0
if ((got)); then
  echo "Local report folder: $REPORT_DIR (not uploaded)"
else
  echo 'Could not retrieve the report; inspect the output above.' >&2
  ((rc)) || rc=3
fi
exit "$rc"
