#!/usr/bin/env bash
# Relay kill switch: "on" makes every /v1/send answer 503 (the gateway then fails
# closed). Works while the relay runs; no restart needed.
# Usage: bash ops/mail/termux/aift-mail-termux-killswitch.sh on|off|status
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
kill_file="$AIFT_MAIL_RELAY_STATE_DIR/KILL"
case "${1:-status}" in
  on) : >"$kill_file"; echo "relay DISABLED (kill file created)" ;;
  off) rm -f "$kill_file"; echo "relay kill file removed" ;;
  status) if [ -e "$kill_file" ]; then echo "DISABLED (kill file present)"; else echo "kill file absent"; fi ;;
  *) echo "usage: $0 on|off|status" >&2; exit 2 ;;
esac
