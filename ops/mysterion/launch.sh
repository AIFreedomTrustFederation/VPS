#!/usr/bin/env bash
# Run Mysterion's commissioning script on a Federation host, with no Google Cloud.
#
# Replaces the Cloud Shell branch of aift-mysterion-genesis.sh, which picked a
# Compute Engine VM with gcloud. Here the target is an Incus instance on a
# machine the Federation controls, or any Linux host reachable over SSH.
#
#   launch.sh --target incus:mysterion --script ./genesis.sh --sha256 <reviewed digest>
#   launch.sh --target ssh:mysterion@host --script ./genesis.sh --sha256 <reviewed digest>
#
# --sha256 must be the digest recorded when the script was reviewed, never one
# computed from the copy about to run. The script is checked against it here,
# staged in a new private directory owned by the target account, and checked
# again on the target right before bash runs it. The target account must not be
# root (checked by its real uid) and must be --user. The report comes back to
# --report-dir and stays local; nothing is uploaded. --dry-run prints only.
#
# The target's login shell must be POSIX (sh, bash, dash, zsh), not csh or fish.
#
# Exit status: the commissioning script's own (its 94 is reported as 95); 2
# refused input; 3 commissioning finished but its report could not be brought
# back; 4 the target refused (root or wrong account, staging path already
# present, or digest mismatch on the target); 5 the target could not be reached
# or the copy failed. Nothing runs after a refusal or a failed copy.
set -Eeuo pipefail
umask 077

usage() {
  sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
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

RUN_ID="${AIFT_LAUNCH_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
[[ "$RUN_ID" =~ ^[0-9]{8}T[0-9]{6}Z-[0-9]{1,10}$ ]] || die 'run id is invalid.'
STAGE_REL=".aift-mysterion-stage/$RUN_ID"
STAGE_FILE="$STAGE_REL/genesis.sh"
REPORT_REL="AIFT-reports/AIFT-MYSTERION-GENESIS-$RUN_ID.txt"
TTY=(); [[ -t 0 && -t 1 ]] && TTY=(-t)
REFUSED=94  # remote marker exit status for a refusal before bash runs

# Both remote scripts run as the target account under a POSIX shell, use only
# validated values, and are sent base64-encoded so no quoting reaches the shell.
ACCOUNT_CHECK='{ [ "$(id -u)" -ne 0 ] && [ "$(id -ru)" -ne 0 ]; } || { echo "BLOCKED: target account is root" >&2; exit '$REFUSED'; }
[ "$(id -un)" = "'"$USER_NAME"'" ] || { echo "BLOCKED: target account is not '"$USER_NAME"'" >&2; exit '$REFUSED'; }'

PREP_SCRIPT="set -u; umask 077
$ACCOUNT_CHECK"'
p="$HOME/.aift-mysterion-stage"
[ ! -L "$p" ] || { echo "BLOCKED: staging parent is a symlink" >&2; exit '$REFUSED'; }
mkdir -p "$p" && chmod 700 "$p" || exit '$REFUSED'
{ [ -d "$p" ] && [ ! -L "$p" ] && [ -O "$p" ]; } || { echo "BLOCKED: staging parent not owned by this account" >&2; exit '$REFUSED'; }
mkdir -m 700 "$p/'"$RUN_ID"'" || { echo "BLOCKED: staging path already exists" >&2; exit '$REFUSED'; }'

RUN_SCRIPT="set -u; umask 077
$ACCOUNT_CHECK"'
d="$HOME/'"$STAGE_REL"'"; f="$d/genesis.sh"
if [ -L "$d" ] || [ ! -d "$d" ] || [ ! -O "$d" ]; then echo "BLOCKED: staging path changed" >&2; exit '$REFUSED'; fi
if [ -L "$f" ] || [ ! -f "$f" ]; then echo "BLOCKED: staged script missing or not a regular file" >&2; rm -rf -- "$d"; exit '$REFUSED'; fi
got=$(sha256sum -- "$f" | cut -d" " -f1)
if [ "$got" != "'"$DIGEST"'" ]; then echo "BLOCKED: staged copy digest $got does not match the reviewed digest" >&2; rm -rf -- "$d"; exit '$REFUSED'; fi
AIFT_ON_VM=1 AIFT_RUN_ID='"$RUN_ID"' bash "$f"; s=$?
rm -rf -- "$d"
[ "$s" -ne '$REFUSED' ] || s=95
exit $s'

# Removes only this run's stage, and only if it is still a directory this account owns.
CLEAN_SCRIPT='d="$HOME/'"$STAGE_REL"'"
if [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ]; then rm -rf -- "$d"; fi'

b64() { printf '%s' "$1" | base64 | tr -d '\n'; }
remote_cmd() { printf 'sh -c "$(printf %%s %s | base64 -d)"' "$(b64 "$1")"; }

run() {
  { printf '+'; printf ' %q' "$@"; printf '\n'; } >&2  # trace on stderr so copies on stdout stay clean
  ((DRY)) || "$@"
}
refused() { echo "BLOCKED: target refused; nothing was run." >&2; exit 4; }
unreachable() { echo "BLOCKED: could not reach the target or copy the script; nothing was run." >&2; exit 5; }
prep_failed() { (($1 == REFUSED)) && refused; unreachable; }

if ((DRY)); then
  printf '# prepare on target (as %s):\n%s\n# run on target:\n%s\n' "$USER_NAME" "$PREP_SCRIPT" "$RUN_SCRIPT" | sed 's/^/#   /'
fi

rc=0 got=0
if [[ "$KIND" == incus ]]; then
  if ((DRY)); then uid='<uid>' gid='<gid>' HOME_DIR="/home/$USER_NAME"; else
    entry=$("$INCUS" exec "$DEST" -- getent passwd "$USER_NAME") || die "user $USER_NAME not found in $DEST."
    IFS=: read -r _ _ uid gid _ HOME_DIR _ <<<"$entry"
    [[ "$uid" =~ ^[1-9][0-9]{2,8}$ && "$gid" =~ ^[0-9]{1,9}$ ]] || die 'unexpected uid or gid for the Mysterion user.'
    [[ "$HOME_DIR" =~ ^/[A-Za-z0-9._/-]+$ && "$HOME_DIR" != *..* ]] || die 'unexpected home directory for the Mysterion user.'
  fi
  as_user() {  # runuser does not open a logind session, so point at the lingering user manager.
    run "$INCUS" exec "$DEST" "$@" -- runuser -l "$USER_NAME" -c \
      "XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus $(remote_cmd "$CMD")"
  }
  # Copies run as the account itself over stdin, so Incus (root) never writes or
  # reads a path inside the account's home, and a planted symlink gains nothing.
  WRITE='umask 077; set -C; cat > "$1"'  # noclobber: refuses an existing file or symlink
  CMD="$PREP_SCRIPT"; as_user || prep_failed $?
  if ((DRY)); then
    run "$INCUS" exec "$DEST" -T -- runuser -u "$USER_NAME" -- sh -c "$WRITE" sh "$HOME_DIR/$STAGE_FILE"
    echo "#   (stdin: $SCRIPT)"
  elif ! run "$INCUS" exec "$DEST" -T -- runuser -u "$USER_NAME" -- sh -c "$WRITE" sh "$HOME_DIR/$STAGE_FILE" <"$SCRIPT"; then
    CMD="$CLEAN_SCRIPT"; as_user >/dev/null 2>&1 || true
    unreachable
  fi
  CMD="$RUN_SCRIPT"; as_user ${TTY[@]+"${TTY[@]}"} || rc=$?
  ((rc == REFUSED)) && refused
  ((DRY)) || mkdir -p -- "$REPORT_DIR"
  out="$REPORT_DIR/${REPORT_REL##*/}"
  if ((DRY)); then
    run "$INCUS" exec "$DEST" -T -- runuser -u "$USER_NAME" -- cat -- "$HOME_DIR/$REPORT_REL"
    echo "#   (stdout: $out)"
  elif run "$INCUS" exec "$DEST" -T -- runuser -u "$USER_NAME" -- cat -- "$HOME_DIR/$REPORT_REL" >"$out.part" </dev/null; then
    mv -- "$out.part" "$out"; got=1
  else
    rm -f -- "$out.part"
  fi
else
  run "$SSH" -- "$DEST" "$(remote_cmd "$PREP_SCRIPT")" || prep_failed $?
  if ! run "$SCP" -q -- "$SCRIPT" "$DEST:$STAGE_FILE"; then
    run "$SSH" -- "$DEST" "$(remote_cmd "$CLEAN_SCRIPT")" >/dev/null 2>&1 || true
    unreachable
  fi
  run "$SSH" ${TTY[@]+"${TTY[@]}"} -- "$DEST" "$(remote_cmd "$RUN_SCRIPT")" || rc=$?
  ((rc == REFUSED)) && refused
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
