#!/usr/bin/env bash
# Proves the full path without the internet:
#   simulated gateway Worker -> signed request -> relay -> Mox webapi -> Mox
#   (loopback mode) -> local mailbox, plus the relay's rejections and kill switch.
# Requires: aift-mail-termux-start.sh loopback  (already running).
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# Progress goes to stderr, unbuffered, so the last line shows how far the test got
# even if Android kills the session (signal 9).
progress() { printf '[loopback-test] %s\n' "$*" >&2; }
progress "starting (pid $$)"
require_node
progress "node $(node --version) found"
[ "$(cat "$AIFT_MAIL_RUN_DIR/mode" 2>/dev/null || true)" = loopback ] \
  || die "loopback mode is not running (bash ops/mail/termux/aift-mail-termux-start.sh loopback)"
{ is_running mox && is_running relay; } || die "Mox or the relay is not running"
export AIFT_MAIL_SECRETS_DIR AIFT_MAIL_LOG_DIR AIFT_MAIL_RELAY_STATE_DIR AIFT_RELAY_PORT \
  AIFT_INCOMING_SINK_PORT AIFT_MAIL_FROM AIFT_MAIL_PUBLIC_BASE_URL
AIFT_MAIL_FROM="$AIFT_MAIL_LOOPBACK_FROM"
progress "loopback mode is running; launching the end-to-end checks"
exec node "$AIFT_MAIL_TERMUX_DIR/loopback-e2e.mjs"
