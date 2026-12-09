#!/usr/bin/env bash
# Drops transactional messages that Mox has held for more than 45 minutes.
# Their one-time links expired after 30 minutes, so delivering them late only
# confuses users and hurts reputation. Webapi has no cancel method, so this runs
# Mox's own admin CLI inside the container.
#
# Filter semantics verified in Mox source (queue/queue.go Filter.apply):
#   -submitted '<-45m' => queued before (now - 45m).
# Default is a dry run that only LISTS; pass --apply to drop.
# Usage: ops/mail/scripts/aift-mail-expire-queue.sh [--apply]
set -euo pipefail
compose_file="${AIFT_MAIL_COMPOSE_FILE:-$(cd "$(dirname "$0")/.." && pwd)/compose.yml}"
account="${AIFT_MOX_ACCOUNT:-no-reply}"
window="${AIFT_MAIL_EXPIRY:-45m}"
mox_cli=(docker compose -f "$compose_file" exec -T mox mox)

echo "messages for account '$account' queued more than $window ago:"
"${mox_cli[@]}" queue list -account "$account" -submitted "<-$window"

if [[ "${1:-}" == "--apply" ]]; then
  "${mox_cli[@]}" queue drop -account "$account" -submitted "<-$window"
  echo "dropped (no DSN is sent; the relay already counted them as expired)"
else
  echo "dry run; re-run with --apply to drop them"
fi
