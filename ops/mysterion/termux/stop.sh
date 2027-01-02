#!/usr/bin/env bash
# Stop Mysterion on this phone: the supervisor, the Hermes gateway and cloudflared,
# then release the Termux wake lock.
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

require_termux
ensure_dirs
touch "$MYST_RUN/stop"

stop_one() {
  local file="$1" needle="$2" label="$3" pid i
  if pid_alive "$file" "$needle"; then
    pid="$(cat "$file")"
    kill "$pid" 2>/dev/null || true
    for ((i = 0; i < 20; i++)); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
    say "$label stopped"
  else
    say "$label was not running"
  fi
  rm -f "$file"
}

stop_one "$MYST_RUN/supervisor.pid" "start.sh" "supervisor"
stop_one "$MYST_RUN/cloudflared.pid" "cloudflared" "cloudflared"
stop_one "$MYST_RUN/gateway.pid" "gateway" "Hermes gateway"
if command -v termux-wake-unlock >/dev/null 2>&1; then
  termux-wake-unlock || true
fi
