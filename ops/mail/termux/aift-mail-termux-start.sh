#!/usr/bin/env bash
# Starts the mail layer on Termux (no Docker, no root): Mox + the signed relay.
#
#   loopback (default)  `mox localserve`: every message is delivered to a local
#                       mailbox on this phone; nothing is sent to the internet.
#   live                `mox serve` on high loopback ports, outbound delivery to
#                       real recipients. Refused unless a fresh preflight says
#                       "CAN DELIVER DIRECTLY". The relay's kill switch (KILL) is
#                       created the first time, so nothing is sent until you
#                       run aift-mail-termux-killswitch.sh off.
#
# Processes are detached with nohup and a Termux wake lock; there is no boot
# autostart (Android may still kill Termux; restart with this script).
# Usage: bash ops/mail/termux/aift-mail-termux-start.sh [loopback|live]
set -Eeuo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

mode="${1:-loopback}"
case "$mode" in loopback | live) ;; *) die "usage: $0 [loopback|live]" ;; esac

require_node
require_mox
ensure_secrets
# A node runs one Mox at a time.
if is_running mox && [ "$(cat "$AIFT_MAIL_RUN_DIR/mode" 2>/dev/null || true)" != "$mode" ]; then
  die "Mox is already running in $(cat "$AIFT_MAIL_RUN_DIR/mode") mode; run aift-mail-termux-stop.sh first"
fi

secret() { tr -d '\r\n' <"$(secret_path "$1")"; }

# Strict port validation: integer 1-65535, no conflicts with other AIFT ports.
validate_imap_port() {
  local p="$AIFT_IMAP_PORT"
  [[ "$p" =~ ^[0-9]+$ ]] || die "AIFT_IMAP_PORT must be a decimal integer, got '$p'"
  (( p >= 1 && p <= 65535 )) || die "AIFT_IMAP_PORT $p out of range 1-65535"
  local other
  for other in "$AIFT_RELAY_PORT" "$AIFT_MOX_HTTP_PORT" "$AIFT_MOX_METRICS_PORT" "$AIFT_MOX_SMTP_PORT" "$AIFT_INCOMING_SINK_PORT"; do
    [[ "$p" != "$other" ]] || die "AIFT_IMAP_PORT $p conflicts with another AIFT port"
  done
}
validate_imap_port

# Loopback logs in as no-reply@localhost (see domains.loopback.conf.template);
# live mode logs in as the real sender address.
if [ "$mode" = loopback ]; then
  AIFT_MOX_WEBAPI_LOGIN="${AIFT_MOX_LOOPBACK_LOGIN:-no-reply@localhost}"
  relay_from="$AIFT_MAIL_LOOPBACK_FROM"
  relay_allow_localhost=1
else
  relay_from="$AIFT_MAIL_FROM"
  relay_allow_localhost=0
fi

# Fill {{PLACEHOLDERS}} in a template. Values never contain '|' or newlines.
# Rejects any remaining {{...}} after substitution.
render() {
  local src="$1" dst="$2" uid ca
  uid="$(id -u)"
  ca="${PREFIX:-/usr}/etc/tls/cert.pem"
  ( umask 077
    sed -e "s|{{UID}}|$uid|g" \
      -e "s|{{SMTP_PORT}}|$AIFT_MOX_SMTP_PORT|g" \
      -e "s|{{HTTP_PORT}}|$AIFT_MOX_HTTP_PORT|g" \
      -e "s|{{METRICS_PORT}}|$AIFT_MOX_METRICS_PORT|g" \
      -e "s|{{RELAY_PORT}}|$AIFT_RELAY_PORT|g" \
      -e "s|{{SINK_PORT}}|$AIFT_INCOMING_SINK_PORT|g" \
      -e "s|{{IMAP_PORT}}|$AIFT_IMAP_PORT|g" \
      -e "s|{{CA_FILE}}|$ca|g" \
      -e "s|{{WEBHOOK_TOKEN}}|$(secret mox-webhook-token)|g" \
      -e "s|{{INCOMING_TOKEN}}|$(secret mox-incoming-token)|g" \
      "$src" >"$dst" )
  chmod 600 "$dst"
  if grep -q '{{' "$dst"; then
    die "unresolved placeholder remaining in $dst"
  fi
}

if [ "$mode" = loopback ]; then
  cfgdir="$AIFT_MAIL_LOOPBACK_DIR"
  if [ ! -f "$cfgdir/localhost.crt" ]; then
    say "Creating the loopback Mox instance (self-signed local certificate, throwaway DKIM key)"
    rm -rf "$cfgdir"
    init_log="$AIFT_MAIL_LOG_DIR/mox-init.log"
    if ! "$AIFT_MOX_BIN" localserve -initonly -ip 127.0.0.1 -dir "$cfgdir" >"$init_log" 2>&1; then
      printf '[AIFT mail] --- output of: mox localserve -initonly ---\n' >&2
      tail -n 30 "$init_log" >&2 || true
      printf '[AIFT mail] --- end of mox output ---\n' >&2
      die "mox localserve -initonly failed (full output: $init_log)"
    fi
    rm -f "$cfgdir/adminpasswd"   # the admin web interface is not enabled
  fi
  render "$AIFT_MAIL_TERMUX_DIR/mox/mox.loopback.conf.template" "$cfgdir/mox.conf"
  render "$AIFT_MAIL_TERMUX_DIR/mox/domains.loopback.conf.template" "$cfgdir/domains.conf"
  chmod 700 "$cfgdir"
  chmod -R go-rwx "$cfgdir"
  "$AIFT_MOX_BIN" -config "$cfgdir/mox.conf" config test >/dev/null 2>&1 \
    || die "Mox rejected the generated loopback config; run: $AIFT_MOX_BIN -config $cfgdir/mox.conf config test"
  mox_cmd=("$AIFT_MOX_BIN" -loglevel info localserve -dir "$cfgdir")
  mox_cfg="$cfgdir/mox.conf"
else
  # --- live gate: fresh preflight verdict required -------------------------------
  [ -f "$AIFT_MAIL_PREFLIGHT_FILE" ] || die "run aift-mail-termux-preflight.sh first"
  node -e '
    const r = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
    const ageMin = (Date.now() - Date.parse(r.checkedAt)) / 60000;
    if (r.verdict !== "CAN DELIVER DIRECTLY") { console.error("preflight verdict is " + r.verdict); process.exit(2); }
    if (!(ageMin >= 0 && ageMin <= 60)) { console.error("preflight is older than 60 minutes"); process.exit(3); }
  ' "$AIFT_MAIL_PREFLIGHT_FILE" || die "live mode refused (this node is not a deliverable mail host; use loopback)"
  cfgdir="$AIFT_MAIL_LIVE_DIR/config"
  [ -f "$cfgdir/domains.conf" ] || die "no $cfgdir/domains.conf (see runbook: Termux live mode)"
  mkdir -p "$AIFT_MAIL_LIVE_DIR/data" "$AIFT_MAIL_LIVE_DIR/tls"
  render "$AIFT_MAIL_TERMUX_DIR/mox/mox.live.conf.template" "$cfgdir/mox.conf"
  [ -f "$AIFT_MAIL_LIVE_DIR/tls/local.crt" ] || die "missing $AIFT_MAIL_LIVE_DIR/tls/local.crt and local.key (loopback-only self-signed pair, see runbook)"
  "$AIFT_MOX_BIN" -config "$cfgdir/mox.conf" config test >/dev/null 2>&1 \
    || die "Mox rejected the live config; run: $AIFT_MOX_BIN -config $cfgdir/mox.conf config test"
  mox_cmd=("$AIFT_MOX_BIN" -config "$cfgdir/mox.conf" serve)
  mox_cfg="$cfgdir/mox.conf"
  # Default-deny: sending stays off until the operator removes the kill file.
  [ -e "$AIFT_MAIL_RELAY_STATE_DIR/KILL" ] || [ -e "$AIFT_MAIL_RUN_DIR/live-armed" ] || {
    : >"$AIFT_MAIL_RELAY_STATE_DIR/KILL"
    : >"$AIFT_MAIL_RUN_DIR/live-armed"
  }
fi
printf '%s' "$mode" >"$AIFT_MAIL_RUN_DIR/mode"

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
else
  warn "termux-wake-lock not found; Android may suspend Termux when the screen is off"
fi

# --- Mox -----------------------------------------------------------------------
if is_running mox; then
  say "Mox already running (pid $(cat "$(pid_file mox)"))"
else
  rotate_log "$AIFT_MAIL_LOG_DIR/mox.log"
  # Mox is a static Go binary. It reads /etc/resolv.conf, which plain Termux does not
  # have, so without help every DNS lookup fails and Mox answers 451 to its own
  # loopback delivery. proot binds Termux's resolv.conf into place (no root needed).
  # UNVERIFIED on a real device; opt out with AIFT_MOX_NO_PROOT=1.
  dns_wrap=()
  if [ ! -s /etc/resolv.conf ] && [ "${AIFT_MOX_NO_PROOT:-0}" != 1 ] \
     && command -v proot >/dev/null 2>&1 && [ -s "${PREFIX:-/usr}/etc/resolv.conf" ]; then
    dns_wrap=(proot -b "${PREFIX:-/usr}/etc/resolv.conf:/etc/resolv.conf")
    say "Mox DNS: using proot to provide /etc/resolv.conf"
  elif [ ! -s /etc/resolv.conf ]; then
    warn "no /etc/resolv.conf and no proot: Mox cannot resolve DNS; loopback delivery will fail with 451 (pkg install proot)"
  fi
  nohup "${dns_wrap[@]}" "${mox_cmd[@]}" >>"$AIFT_MAIL_LOG_DIR/mox.log" 2>&1 &
  echo $! >"$(pid_file mox)"
  say "Mox starting (pid $!), log: $AIFT_MAIL_LOG_DIR/mox.log"
fi
wait_for_http "http://127.0.0.1:$AIFT_MOX_METRICS_PORT/metrics" 40 \
  || die "Mox did not come up; see $AIFT_MAIL_LOG_DIR/mox.log"

# Set account passwords from the secret files (read from stdin, never argv).
# Existing accounts only; FIAM account is provisioned by the commissioning script.
"$AIFT_MOX_BIN" -config "$mox_cfg" setaccountpassword no-reply <"$(secret_path mox-webapi-password)" >/dev/null 2>&1 \
  || die "could not set the no-reply account password"
if [ "$mode" = loopback ]; then
  "$AIFT_MOX_BIN" -config "$mox_cfg" setaccountpassword mox <"$(secret_path mox-mailbox-password)" >/dev/null 2>&1 \
    || die "could not set the mailbox password"
fi
# Best-effort for the dedicated FIAM account if it exists in config.
if grep -q '^[[:space:]]*fiam-acceptance:' "$cfgdir/domains.conf" 2>/dev/null; then
  "$AIFT_MOX_BIN" -config "$mox_cfg" setaccountpassword fiam-acceptance <"$(secret_path fiam-imap-password)" >/dev/null 2>&1 \
    || warn "could not set fiam-acceptance password (account may need restart to appear)"
fi

# --- relay ---------------------------------------------------------------------
if is_running relay; then
  say "Relay already running (pid $(cat "$(pid_file relay)"))"
else
  rotate_log "$AIFT_MAIL_LOG_DIR/relay.log"
  relay_env=(
    "MAIL_FROM=$relay_from"
    "MAIL_ALLOW_LOCALHOST_SENDER=$relay_allow_localhost"
    "MAIL_PUBLIC_BASE_URL=$AIFT_MAIL_PUBLIC_BASE_URL"
    "MAIL_RELAY_LISTEN_HOST=127.0.0.1"
    "MAIL_RELAY_PORT=$AIFT_RELAY_PORT"
    "MAIL_RELAY_STATE_DIR=$AIFT_MAIL_RELAY_STATE_DIR"
    "MAIL_RELAY_KILL_FILE=$AIFT_MAIL_RELAY_STATE_DIR/KILL"
    "MOX_WEBAPI_URL=http://127.0.0.1:$AIFT_MOX_HTTP_PORT/webapi/v0/"
    "MOX_WEBAPI_LOGIN=$AIFT_MOX_WEBAPI_LOGIN"
    "MAIL_RELAY_HMAC_SECRET_FILE=$(secret_path relay-hmac-secret)"
    "MAIL_RELAY_HASH_KEY_FILE=$(secret_path relay-hash-key)"
    "MOX_WEBHOOK_TOKEN_FILE=$(secret_path mox-webhook-token)"
    "MOX_WEBAPI_PASSWORD_FILE=$(secret_path mox-webapi-password)"
  )
  if [ "$mode" = loopback ]; then
    # Loopback has no deliverability to protect: lift the warm-up ceiling so tests can repeat.
    relay_env+=("MAIL_WARMUP_START=2026-01-01" "MAIL_DAILY_CAP_MAX=${AIFT_MAIL_DAILY_CAP_MAX:-100}")
  else
    relay_env+=("MAIL_WARMUP_START=${AIFT_MAIL_WARMUP_START:-}" "MAIL_DAILY_CAP_MAX=${AIFT_MAIL_DAILY_CAP_MAX:-1000}")
  fi
  env "${relay_env[@]}" nohup node "$AIFT_MAIL_REPO_ROOT/ops/mail/relay/src/main.mjs" >>"$AIFT_MAIL_LOG_DIR/relay.log" 2>&1 &
  echo $! >"$(pid_file relay)"
  say "Relay starting (pid $!), log: $AIFT_MAIL_LOG_DIR/relay.log"
fi
wait_for_http "http://127.0.0.1:$AIFT_RELAY_PORT/healthz" 20 \
  || die "relay did not come up; see $AIFT_MAIL_LOG_DIR/relay.log"

cat <<EOT

Mail layer is UP in $mode mode (127.0.0.1 only):
  relay   http://127.0.0.1:$AIFT_RELAY_PORT/v1/send   (signed requests from the gateway/test)
  Mox     webapi/webmail http://127.0.0.1:$AIFT_MOX_HTTP_PORT   SMTP 127.0.0.1:$AIFT_MOX_SMTP_PORT
  IMAPS   private 127.0.0.1:$AIFT_IMAP_PORT (FIAM acceptance)
Check:   bash ops/mail/termux/aift-mail-termux-status.sh
Prove:   bash ops/mail/termux/aift-mail-termux-loopback-test.sh
Stop:    bash ops/mail/termux/aift-mail-termux-stop.sh
EOT
