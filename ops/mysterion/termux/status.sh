#!/usr/bin/env bash
# Show whether Mysterion is running on this phone. Never prints the tunnel token.
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

require_termux
read_role; echo "role: $ROLE"
if [ -d "$MYST_SRC/.git" ]; then
  echo "hermes checkout: $(git -C "$MYST_SRC" rev-parse HEAD) (pinned $HERMES_TAG $HERMES_COMMIT)"
else
  echo "hermes checkout: not installed"
fi
for item in "supervisor:$MYST_RUN/supervisor.pid:start.sh" "gateway:$MYST_RUN/gateway.pid:gateway" "cloudflared:$MYST_RUN/cloudflared.pid:cloudflared"; do
  IFS=: read -r label file needle <<< "$item"
  if pid_alive "$file" "$needle"; then
    echo "$label: running (pid $(cat "$file"))"
  else
    echo "$label: stopped"
  fi
done
if port_listening "$WEBAPP_PORT"; then
  echo "webapp 127.0.0.1:$WEBAPP_PORT: listening"
else
  echo "webapp 127.0.0.1:$WEBAPP_PORT: not listening"
fi
if [ -f "$MYST_WEBAPP_DIST/index.html" ]; then
  echo "webapp bundle: installed"
else
  echo "webapp bundle: missing"
fi
rc=0
check_token_file || rc=$?
case "$rc" in
  0) echo "tunnel token file: present, mode 0600" ;;
  2) echo "tunnel token file: present, but not mode 0600" ;;
  *) echo "tunnel token file: missing or empty ($MYST_TOKEN_FILE)" ;;
esac
if [ -f "$MYST_SYNC_CONF" ]; then
  echo "standby sync: configured"
else
  echo "standby sync: not configured"
fi
if [ -f "$MYST_BACKUP_DIR/mysterion-state.tgz" ]; then
  echo "latest local backup: $MYST_BACKUP_DIR/mysterion-state.tgz ($(date -r "$MYST_BACKUP_DIR/mysterion-state.tgz" '+%Y-%m-%d %H:%M' 2>/dev/null || echo unknown))"
fi
