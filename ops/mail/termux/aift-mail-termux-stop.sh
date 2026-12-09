#!/usr/bin/env bash
# Stops the relay and Mox (graceful first), and releases the Termux wake lock.
# Safe to run when nothing is running. State and secrets are kept.
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

stop_pid() {
  local name="$1" pf pid i
  pf="$(pid_file "$name")"
  if ! is_running "$name"; then
    rm -f "$pf"
    echo "$name: not running"
    return 0
  fi
  pid="$(cat "$pf")"
  kill -TERM "$pid" 2>/dev/null || true
  for ((i = 0; i < 20; i++)); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
    echo "$name: killed (did not stop on TERM)"
  else
    echo "$name: stopped"
  fi
  rm -f "$pf"
}

stop_pid relay

mode="$(cat "$AIFT_MAIL_RUN_DIR/mode" 2>/dev/null || echo loopback)"
if is_running mox; then
  cfg="$AIFT_MAIL_LOOPBACK_DIR/mox.conf"
  [ "$mode" = live ] && cfg="$AIFT_MAIL_LIVE_DIR/config/mox.conf"
  # `mox stop` asks the running instance to shut down cleanly via its control socket.
  "$AIFT_MOX_BIN" -config "$cfg" stop >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    is_running mox || break
    sleep 0.5
  done
fi
stop_pid mox
rm -f "$AIFT_MAIL_RUN_DIR/mode"
if command -v termux-wake-unlock >/dev/null 2>&1; then
  termux-wake-unlock || true
fi
echo "mail layer stopped"
