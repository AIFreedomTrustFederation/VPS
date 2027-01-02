#!/usr/bin/env bash
# Back up Mysterion's non-secret profile state on the primary phone, and push it
# to the standby phone over SSH on the local Wi-Fi when sync.conf exists.
#
#   bash ops/mysterion/termux/sync.sh            make the backup, push if configured
#   bash ops/mysterion/termux/sync.sh --local    make the backup tarball only
#
# Backup contents: profiles/mysterion/SOUL.md, memories/, skills/ and
# ~/AIFT-workspace/mysterion. Never .env, auth.json, sessions or tokens.
# The standby receives it in ~/.aift-mysterion/incoming/ and does not apply it;
# applying it is a manual step during failover (see README).
set -Eeuo pipefail
umask 077
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

LOCAL_ONLY=0
case "${1:-}" in
  --local) LOCAL_ONLY=1 ;;
  "") ;;
  *) die "usage: sync.sh [--local]" ;;
esac

require_termux
ensure_dirs
read_role; [ "$ROLE" = primary ] || die "sync runs on the primary phone only."

cd "$HOME"
items=()
for p in .hermes/profiles/mysterion/SOUL.md .hermes/profiles/mysterion/memories \
         .hermes/profiles/mysterion/skills AIFT-workspace/mysterion; do
  [ -e "$p" ] && items+=("$p")
done
((${#items[@]})) || die "nothing to back up: the mysterion profile was not found."
tmp="$MYST_BACKUP_DIR/.mysterion-state.tgz.tmp"
# Keep anything secret-looking out of the backup itself, not only out of the restore.
tar czf "$tmp" --exclude='.env*' --exclude='auth.json' --exclude='credentials.json' \
  --exclude='token' --exclude='*.token' --exclude='*.pem' --exclude='*.key' \
  "${items[@]}"
mv "$tmp" "$MYST_BACKUP_DIR/mysterion-state.tgz"
say "backup written: $MYST_BACKUP_DIR/mysterion-state.tgz"

((LOCAL_ONLY)) && exit 0
[ -f "$MYST_SYNC_CONF" ] || { say "no $MYST_SYNC_CONF; standby push skipped"; exit 0; }

STANDBY_HOST="" STANDBY_PORT=8022 STANDBY_USER="" SSH_KEY="$MYST_HOME/standby_ed25519"
# shellcheck source=/dev/null
. "$MYST_SYNC_CONF"
[[ "$STANDBY_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || die "sync.conf: STANDBY_HOST missing or invalid"
[[ "$STANDBY_PORT" =~ ^[0-9]+$ ]] || die "sync.conf: STANDBY_PORT invalid"
[[ "$STANDBY_USER" =~ ^[A-Za-z0-9._-]+$ ]] || die "sync.conf: STANDBY_USER missing or invalid"
[ -f "$SSH_KEY" ] || die "sync.conf: SSH key $SSH_KEY not found"

SSH_OPTS=(-i "$SSH_KEY" -p "$STANDBY_PORT" -o BatchMode=yes -o ConnectTimeout=15 \
  -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$MYST_HOME/standby_known_hosts")
ssh "${SSH_OPTS[@]}" "$STANDBY_USER@$STANDBY_HOST" 'mkdir -p ~/.aift-mysterion/incoming && chmod 700 ~/.aift-mysterion/incoming'
rsync -t -e "ssh ${SSH_OPTS[*]}" "$MYST_BACKUP_DIR/mysterion-state.tgz" \
  "$STANDBY_USER@$STANDBY_HOST:.aift-mysterion/incoming/mysterion-state.tgz"
say "pushed backup to the standby phone"
