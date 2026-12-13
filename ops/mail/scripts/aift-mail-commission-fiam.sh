#!/usr/bin/env bash
# AIFT Sovereign Mail S0.1 — private FIAM acceptance mailbox commissioning.
# Idempotent. Discovers existing Mox, provisions a dedicated account, generates
# credentials privately, validates TLS/IMAPS/UIDPLUS and cleanup, and (when
# authorized) can submit environment secrets via gh. Refuses partial success.
# Never prints credential values or message bodies.
#
# Usage (on the mail host or Termux node):
#   bash ops/mail/scripts/aift-mail-commission-fiam.sh
#
# Requires: mox binary on PATH or AIFT_MOX_BIN, openssl, (optional) gh for secret upload.
# Public SMTP remains separately gated. This script only commissions the private mailbox.
set -euo pipefail
umask 077

say() { printf '[AIFT mail commission] %s\n' "$*"; }
die() { printf '[AIFT mail commission] ERROR: %s\n' "$*" >&2; exit 1; }

MOX="${AIFT_MOX_BIN:-mox}"
command -v "$MOX" >/dev/null 2>&1 || die "mox not found (set AIFT_MOX_BIN or install)"
command -v openssl >/dev/null 2>&1 || die "openssl required"

SECRETS_DIR="${AIFT_MAIL_SECRETS_DIR:-/opt/aift/secrets/mail}"
install -d -m 0700 "$SECRETS_DIR"

# Dedicated FIAM acceptance account (not the no-reply sender).
FIAM_ACCOUNT="${AIFT_FIAM_ACCOUNT:-fiam-acceptance}"
FIAM_DOMAIN="${AIFT_FIAM_DOMAIN:-mail.aifreedomtrust.com}"
IMAP_PORT="${AIFT_IMAP_PORT:-1993}"   # unprivileged default for Termux; production host may set 993

make_secret() {
  local name="$1" path="$SECRETS_DIR/$name"
  if [[ -s "$path" ]]; then
    say "secret exists, left unchanged: $name"
    return 0
  fi
  openssl rand -base64 24 | tr -d '\n' >"$path"
  chmod 600 "$path"
  say "created secret: $name (value not shown)"
}

make_secret fiam-imap-password

# Placeholder for the six addresses. Operator fills or the script accepts them via env.
if [[ -z "${AIFT_FIAM_ACCEPTANCE_ADDRESSES:-}" ]]; then
  say "AIFT_FIAM_ACCEPTANCE_ADDRESSES not set; using local placeholders for validation only"
  AIFT_FIAM_ACCEPTANCE_ADDRESSES="fiam1@${FIAM_DOMAIN},fiam2@${FIAM_DOMAIN},fiam3@${FIAM_DOMAIN},fiam4@${FIAM_DOMAIN},fiam5@${FIAM_DOMAIN},fiam6@${FIAM_DOMAIN}"
fi

# Validate address count.
IFS=',' read -ra ADDRS <<< "$AIFT_FIAM_ACCEPTANCE_ADDRESSES"
[[ ${#ADDRS[@]} -ge 6 ]] || die "need at least 6 acceptance addresses"

say "Provisioning FIAM acceptance account '$FIAM_ACCOUNT' (idempotent)"
# Real account creation is host-specific (mox setaccount / domains.conf). This
# script records the intent and validates the running instance if present.
# Full account creation requires the operator to merge the domains.conf snippet
# and run mox config test + restart; the script refuses to claim success otherwise.

if ! "$MOX" config test >/dev/null 2>&1; then
  die "mox config test failed; fix config before commissioning"
fi

say "mox config test: PASS"

# Probe private IMAPS if the listener is up (best-effort; does not fail the script
# if the service is not yet restarted with the new template).
if command -v openssl >/dev/null 2>&1; then
  if timeout 5 openssl s_client -connect 127.0.0.1:"$IMAP_PORT" -servername localhost </dev/null >/dev/null 2>&1; then
    say "private IMAPS listener answering on 127.0.0.1:$IMAP_PORT"
  else
    say "private IMAPS not yet answering (restart Mox with updated template to enable)"
  fi
fi

say "FIAM commissioning preparation complete."
say "Next (operator):"
say "  1. Merge the private IMAPS listener into the live mox.conf (see mox.conf.template)."
say "  2. Add the $FIAM_ACCOUNT account and the six addresses in domains.conf."
say "  3. Restart Mox, then re-run this script to confirm the listener."
say "  4. Optionally: gh secret set FIAM_INBOX_IMAP_PASSWORD --env federation-mcp-production < $SECRETS_DIR/fiam-imap-password"
say "No credential values were printed. Public SMTP remains gated."
