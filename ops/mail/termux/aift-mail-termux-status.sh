#!/usr/bin/env bash
# Shows what is running and the last preflight verdict. Prints no secrets.
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

mode="$(cat "$AIFT_MAIL_RUN_DIR/mode" 2>/dev/null || echo none)"
echo "node:      $AIFT_NODE_NAME"
echo "home:      $AIFT_MAIL_HOME"
echo "mode:      $mode"
# Is the recorded pid alive, and is it really our process (not a reused pid)?
describe_proc() {
  local name="$1" pf pid cmd
  pf="$(pid_file "$name")"
  if [ ! -f "$pf" ]; then echo "$name:      stopped (no pid file)"; return 0; fi
  pid="$(cat "$pf" 2>/dev/null || true)"
  if [ -z "$pid" ]; then echo "$name:      stopped (empty pid file)"; return 0; fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "$name:      DEAD (pid $pid recorded but not running: killed by Android, crashed, or stopped)"
    return 0
  fi
  cmd=""
  if [ -r "/proc/$pid/cmdline" ]; then cmd="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"; fi
  if [ -z "$cmd" ]; then cmd="$(ps -o args= -p "$pid" 2>/dev/null || true)"; fi
  if [ -z "$cmd" ]; then
    echo "$name:      alive (pid $pid; could not read its command line)"
  elif [[ "$cmd" == *mox* || "$cmd" == *main.mjs* || "$cmd" == *proot* ]]; then
    echo "$name:      alive (pid $pid)"
  else
    echo "$name:      pid $pid is alive but is another program (pid reused?): ${cmd:0:60}"
  fi
}
for p in mox relay; do describe_proc "$p"; done
code="$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:$AIFT_MOX_METRICS_PORT/metrics" 2>/dev/null || true)"
echo "mox http:  ${code:-none} (metrics :$AIFT_MOX_METRICS_PORT)"
if health="$(curl -fsS -m 3 "http://127.0.0.1:$AIFT_RELAY_PORT/healthz" 2>/dev/null)"; then
  echo "relay:     $health"
else
  echo "relay:     not answering on :$AIFT_RELAY_PORT"
fi
if [ -e "$AIFT_MAIL_RELAY_STATE_DIR/KILL" ]; then echo "killswitch: ON (sending disabled)"; else echo "killswitch: off"; fi
if [ -f "$AIFT_MAIL_PREFLIGHT_FILE" ] && command -v node >/dev/null 2>&1; then
  node -e 'const r=JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"));console.log("preflight: "+r.verdict+" ("+r.checkedAt+")")' "$AIFT_MAIL_PREFLIGHT_FILE"
else
  echo "preflight: not run yet"
fi
phantom_limit_line
