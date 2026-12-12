#!/usr/bin/env bash
# Kill switch for the mail relay. "on" makes every /v1/send answer 503 within
# one request (the gateway then fails closed: email_send_failed, no account is
# verified). Mox's queue is not touched; use aift-mail-expire-queue.sh for that.
# Usage: ops/mail/scripts/aift-mail-killswitch.sh on|off|status
set -euo pipefail
root="${AIFT_MAIL_ROOT:-/opt/aift/mail}"
kill_file="$root/relay-state/KILL"
case "${1:-status}" in
  on)
    touch "$kill_file"
    chmod 0644 "$kill_file"
    echo "relay DISABLED (kill file present: $kill_file)"
    ;;
  off)
    rm -f "$kill_file"
    echo "relay kill file removed; MAIL_RELAY_DISABLED in the environment may still disable it"
    ;;
  status)
    if [[ -e "$kill_file" ]]; then echo "DISABLED (kill file present)"; else echo "kill file absent"; fi
    curl -fsS --max-time 5 http://127.0.0.1:8787/healthz || echo "relay /healthz not answering"
    echo
    ;;
  *)
    echo "usage: $0 on|off|status" >&2
    exit 2
    ;;
esac
