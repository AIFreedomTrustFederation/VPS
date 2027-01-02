#!/usr/bin/env bash
# Start Mysterion on the phone: Hermes gateway (which serves the Webapp on
# 127.0.0.1:9120), cloudflared for the "mysterion" tunnel, and a small
# supervisor that restarts either one if it dies.
#
#   bash ops/mysterion/termux/start.sh            start (in the background)
#   bash ops/mysterion/termux/start.sh --install-boot   also start after reboot (Termux:Boot)
#   bash ops/mysterion/termux/start.sh --no-tunnel      Hermes only (for a local check)
#
# On a phone whose role is "standby", this is the manual failover switch: run it
# only after Mysterion is stopped on the primary, so two copies never diverge.
set -Eeuo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

INSTALL_BOOT=0 TUNNEL=1 SUPERVISE=0
while (($#)); do
  case "$1" in
    --install-boot) INSTALL_BOOT=1; shift ;;
    --no-tunnel) TUNNEL=0; shift ;;
    --supervise) SUPERVISE=1; shift ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

require_termux
ensure_dirs
read_role

SUP_PID="$MYST_RUN/supervisor.pid"
GW_PID="$MYST_RUN/gateway.pid"
CF_PID="$MYST_RUN/cloudflared.pid"
HERMES_LOG_DIR="${HERMES_HOME:-$HOME/.hermes}/logs"

start_gateway() {
  local hermes
  hermes="$(hermes_bin)" || { warn "hermes is not installed; run setup.sh"; return 1; }
  mkdir -p "$HERMES_LOG_DIR"
  if [ -f "$MYST_WEBAPP_DIST/index.html" ]; then
    export HERMES_WEBAPP_DIST="$MYST_WEBAPP_DIST"
  else
    warn "Webapp bundle missing; 127.0.0.1:$WEBAPP_PORT may not serve the Webapp"
  fi
  # No systemd on Android: the gateway runs in the foreground, detached here.
  nohup "$hermes" gateway run >> "$HERMES_LOG_DIR/gateway.log" 2>&1 < /dev/null &
  echo $! > "$GW_PID"
  say "Hermes gateway started (pid $(cat "$GW_PID")), log $HERMES_LOG_DIR/gateway.log"
}

start_tunnel() {
  local rc=0
  check_token_file || rc=$?
  if ((rc == 1)); then
    warn "no tunnel token at $MYST_TOKEN_FILE; the tunnel is not started"
    return 1
  elif ((rc == 2)); then
    warn "$MYST_TOKEN_FILE must be mode 0600 (chmod 600 it); the tunnel is not started"
    return 1
  fi
  command -v cloudflared >/dev/null 2>&1 || { warn "cloudflared is not installed; run setup.sh"; return 1; }
  # The token is read by cloudflared from the file; it is never put on the command line.
  nohup cloudflared tunnel run --no-autoupdate --token-file "$MYST_TOKEN_FILE" \
    >> "$MYST_LOG/cloudflared.log" 2>&1 < /dev/null &
  echo $! > "$CF_PID"
  say "cloudflared started (pid $(cat "$CF_PID")), log $MYST_LOG/cloudflared.log"
}

supervise() {
  echo $BASHPID > "$SUP_PID"
  local interval="${AIFT_MYST_INTERVAL:-15}" sync_every="${AIFT_MYST_SYNC_EVERY:-3600}" last_sync=0 now
  trap 'exit 0' TERM INT
  while :; do
    if [ -f "$MYST_RUN/stop" ]; then exit 0; fi
    if ! pid_alive "$GW_PID" "gateway"; then
      warn "Hermes gateway is not running; starting it"
      start_gateway || true
    fi
    if ((TUNNEL)) && ! pid_alive "$CF_PID" "cloudflared"; then
      start_tunnel || true
    fi
    now="$(date +%s)"
    read_role
    if [ "$ROLE" = primary ] && [ -f "$MYST_SYNC_CONF" ] && ((now - last_sync >= sync_every)); then
      bash "$HERE/sync.sh" >> "$MYST_LOG/sync.log" 2>&1 || warn "standby sync failed; see $MYST_LOG/sync.log"
      last_sync="$now"
    fi
    sleep "$interval" &
    wait $! || true
  done
}

if ((SUPERVISE)); then
  supervise
  exit 0
fi

# One starter at a time, so a boot hook and a manual start can't both launch a supervisor.
LOCK="$MYST_RUN/start.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  # A lock left by a crash counts as stale after about two minutes.
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
    rmdir "$LOCK" 2>/dev/null || true
    mkdir "$LOCK" 2>/dev/null || die "another start is in progress"
  else
    die "another start is in progress"
  fi
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

if pid_alive "$SUP_PID" "start.sh"; then
  say "already running (supervisor pid $(cat "$SUP_PID"))"
else
  rm -f "$MYST_RUN/stop"
  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || warn "termux-wake-lock failed"
  else
    warn "termux-wake-lock not found (it comes with termux-tools: pkg install termux-tools); Android may suspend Termux"
  fi
  if [ "$ROLE" = standby ]; then
    say "this phone is the standby: make sure Mysterion is stopped on the primary before continuing"
  fi
  args=(--supervise)
  ((TUNNEL)) || args+=(--no-tunnel)
  nohup bash "$HERE/start.sh" "${args[@]}" >> "$MYST_LOG/supervisor.log" 2>&1 < /dev/null &
  echo $! > "$SUP_PID"
  say "supervisor started (pid $(cat "$SUP_PID")), role $ROLE"
fi

if ((INSTALL_BOOT)); then
  bash "$HERE/boot.sh" --install
fi
