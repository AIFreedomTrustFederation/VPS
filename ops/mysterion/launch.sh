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
set -Eeuo pipefail
umask 077

usage() {
  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}
die() { echo "BLOCKED: $*" >&2; exit 2; }

TARGET='' SCRIPT='' DIGEST='' USER_NAME=mysterion REPORT_DIR="${HOME:-.}/AIFT-reports" DRY=0
INCUS="${AIFT_INCUS:-incus}" SSH="${AIFT_SSH:-ssh}" SCP="${AIFT_SCP:-scp}"
while (($#)); do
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
actual=$(sha256sum -- "$SCRIPT" | awk '{print $1}')
[[ "$actual" == "$DIGEST" ]] || die "script digest $actual does not match --sha256; nothing copied."

case "$TARGET" in
  incus:*) KIND=incus; DEST="${TARGET#incus:}"
    [[ "$DEST" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || die 'incus instance name is invalid.' ;;
  ssh:*) KIND=ssh; DEST="${TARGET#ssh:}"
    [[ "$DEST" =~ ^([a-z_][a-z0-9_-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}$ ]] || die 'ssh target must be user@host or a host alias.'
    [[ "$DEST" != root@* ]] || die 'ssh target must not be root.' ;;
  *) die 'target must be incus:<instance> or ssh:<user@host>.' ;;
esac

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
STAGE="aift-mysterion-$RUN_ID.sh"
REPORT_REL="AIFT-reports/AIFT-MYSTERION-GENESIS-$RUN_ID.txt"
ENV_PREFIX="AIFT_ON_VM=1 AIFT_RUN_ID=$RUN_ID"

run() {
  printf '+'; printf ' %q' "$@"; printf '\n'
  ((DRY)) || "$@"
}

rc=0
if [[ "$KIND" == incus ]]; then
  HOME_DIR="/home/$USER_NAME"
  if ((DRY)); then uid='<uid>'; else
    uid=$("$INCUS" exec "$DEST" -- id -u "$USER_NAME") || die "user $USER_NAME not found in $DEST."
    [[ "$uid" =~ ^[1-9][0-9]{2,8}$ ]] || die 'unexpected uid for the Mysterion user.'
  fi
  run "$INCUS" file push --mode 0700 --uid "$uid" -- "$SCRIPT" "$DEST$HOME_DIR/$STAGE"
  # runuser does not open a logind session, so point at the lingering user manager.
  run "$INCUS" exec "$DEST" -t -- runuser -l "$USER_NAME" -c \
    "XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus $ENV_PREFIX bash \$HOME/$STAGE" || rc=$?
  ((DRY)) || mkdir -p -- "$REPORT_DIR"
  run "$INCUS" file pull "$DEST$HOME_DIR/$REPORT_REL" "$REPORT_DIR/" || echo 'Could not retrieve the report; inspect the output above.'
else
  run "$SCP" -q -- "$SCRIPT" "$DEST:$STAGE"
  run "$SSH" -t "$DEST" "chmod 700 \$HOME/$STAGE && $ENV_PREFIX bash \$HOME/$STAGE" || rc=$?
  ((DRY)) || mkdir -p -- "$REPORT_DIR"
  run "$SCP" -q -- "$DEST:$REPORT_REL" "$REPORT_DIR/" || echo 'Could not retrieve the report; inspect the output above.'
fi
((DRY)) || echo "Local report folder: $REPORT_DIR (not uploaded)"
exit "$rc"
