#!/usr/bin/env bash
# Termux:Boot helper.
#   bash ops/mysterion/termux/boot.sh --install    put the boot hook in ~/.termux/boot/
#   bash ops/mysterion/termux/boot.sh --uninstall  remove it
#   bash ops/mysterion/termux/boot.sh              what the boot hook runs
# The hook starts Mysterion only when this phone's role is "primary" and nobody
# stopped it by hand: stop.sh leaves a stop flag that survives a reboot, so a
# stopped primary stays off until someone runs start.sh on it again. A standby
# phone stays off after a reboot until someone runs start.sh on it by hand.
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

BOOT_DIR="${AIFT_MYST_BOOT_DIR:-$HOME/.termux/boot}"
HOOK="$BOOT_DIR/aift-mysterion.sh"

case "${1:-}" in
  --install)
    require_termux
    mkdir -p "$BOOT_DIR"
    cat > "$HOOK" <<EOF
#!$(command -v bash || echo /data/data/com.termux/files/usr/bin/bash)
# Installed by ops/mysterion/termux/boot.sh. Starts Mysterion after reboot if this phone is primary.
sleep 20
exec bash "$HERE/boot.sh"
EOF
    chmod 700 "$HOOK"
    say "boot hook installed: $HOOK (needs the Termux:Boot app, opened once after install)"
    ;;
  --uninstall)
    rm -f "$HOOK"
    say "boot hook removed"
    ;;
  "")
    require_termux
    read_role
    if [ -f "$MYST_RUN/stop" ]; then
      say "Mysterion was stopped by hand before this reboot; not starting it (run start.sh to start it)"
      exit 0
    fi
    if [ "$ROLE" = primary ]; then
      exec bash "$HERE/start.sh"
    fi
    say "role is standby; not starting Mysterion at boot"
    ;;
  *) die "usage: boot.sh [--install|--uninstall]" ;;
esac
