#!/usr/bin/env bash
# Read-only preflight: can this node deliver mail directly, or is it dev/test only?
# Checks outbound port 25 (reads the 220 banner of gmail-smtp-in.l.google.com and
# closes; sends NO mail), the public IP, whether it looks like CGNAT, and the PTR.
# Writes the result to $AIFT_MAIL_HOME/preflight.json (0600).
#
# Usage: bash ops/mail/termux/aift-mail-termux-preflight.sh [--json]
# Exit:  0 = CAN DELIVER DIRECTLY, 3 = DEV/TEST NODE ONLY, 1 = the check itself failed.
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_node
ensure_dirs
export AIFT_MAIL_HOSTNAME="${AIFT_MAIL_HOSTNAME:-mail.aifreedomtrust.com}"
export AIFT_PREFLIGHT_OUT="$AIFT_MAIL_PREFLIGHT_FILE"
rc=0
node "$AIFT_MAIL_TERMUX_DIR/preflight.mjs" "$@" || rc=$?
# Non-fatal extra check: Android's background-process limit (read-only, only if adb
# is already connected). Kept off stdout in --json mode so the JSON stays valid.
case " $* " in
  *" --json "*) phantom_limit_line >&2 ;;
  *) phantom_limit_line ;;
esac
exit "$rc"
