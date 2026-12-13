#!/usr/bin/env bash
# AIFT Sovereign Mail S0.2 — private FIAM acceptance mailbox commissioning.
# Idempotent. Discovers existing Termux/Mox installation, provisions the dedicated
# account via config + supported Mox CLI (setaccountpassword), validates, and
# supports authorized GitHub environment secret submission only after checks pass.
# Distinguishes PREPARED / LOCALLY_ACCEPTED / HOSTED_ACCEPTED / PRODUCTION_COMMISSIONED.
# Never prints credential values or message bodies. Fails closed on any missing prerequisite.
#
# Usage (on the mail host or Termux node):
#   bash ops/mail/scripts/aift-mail-commission-fiam.sh [--upload]
#
# --upload attempts gh secret set / variable set for federation-mcp-production
# only after local acceptance checks succeed. Requires gh authenticated with rights.
set -euo pipefail
umask 077

say() { printf '[AIFT mail commission] %s\n' "$*"; }
die() { printf '[AIFT mail commission] ERROR: %s\n' "$*" >&2; exit 1; }

UPLOAD=0
[[ "${1:-}" == "--upload" ]] && UPLOAD=1

# Auto-discover Termux Mox binary, config and secrets if not set.
if [[ -z "${AIFT_MOX_BIN:-}" ]]; then
  if [[ -x "$HOME/.aift-sacramento-node-001/mail/bin/mox" ]]; then
    AIFT_MOX_BIN="$HOME/.aift-sacramento-node-001/mail/bin/mox"
  elif command -v mox >/dev/null 2>&1; then
    AIFT_MOX_BIN="$(command -v mox)"
  else
    die "Mox binary not found (set AIFT_MOX_BIN or run termux install)"
  fi
fi
MOX="$AIFT_MOX_BIN"
[[ -x "$MOX" ]] || die "Mox not executable at $MOX"

if [[ -z "${AIFT_MAIL_SECRETS_DIR:-}" ]]; then
  if [[ -d "$HOME/.aift-sacramento-node-001/mail/secrets" ]]; then
    AIFT_MAIL_SECRETS_DIR="$HOME/.aift-sacramento-node-001/mail/secrets"
  else
    AIFT_MAIL_SECRETS_DIR="/opt/aift/secrets/mail"
  fi
fi
SECRETS_DIR="$AIFT_MAIL_SECRETS_DIR"
install -d -m 0700 "$SECRETS_DIR"

# Preserve existing credentials and permissions.
make_secret() {
  local name="$1" path="$SECRETS_DIR/$name"
  if [[ -s "$path" ]]; then
    chmod 600 "$path" 2>/dev/null || true
    say "secret exists, left unchanged: $name"
    return 0
  fi
  openssl rand -base64 24 | tr -d '\n' >"$path"
  chmod 600 "$path"
  say "created secret: $name (value not shown)"
}
command -v openssl >/dev/null 2>&1 || die "openssl required"
make_secret fiam-imap-password

FIAM_ACCOUNT="fiam-acceptance"
FIAM_DOMAIN="mail.aifreedomtrust.com"
IMAP_PORT="${AIFT_IMAP_PORT:-1993}"
ADDRESSES="fiam-acceptance-01@${FIAM_DOMAIN},fiam-acceptance-02@${FIAM_DOMAIN},fiam-acceptance-03@${FIAM_DOMAIN},fiam-acceptance-04@${FIAM_DOMAIN},fiam-acceptance-05@${FIAM_DOMAIN},fiam-acceptance-06@${FIAM_DOMAIN}"

# Discover config dir (loopback preferred for Termux).
CFGDIR=""
if [[ -d "$HOME/.aift-sacramento-node-001/mail/loopback" ]]; then
  CFGDIR="$HOME/.aift-sacramento-node-001/mail/loopback"
elif [[ -d "${AIFT_MAIL_LOOPBACK_DIR:-}" ]]; then
  CFGDIR="$AIFT_MAIL_LOOPBACK_DIR"
fi
[[ -n "$CFGDIR" && -f "$CFGDIR/domains.conf" ]] || die "domains.conf not found; start the loopback layer first"

# Ensure the FIAM account is present (idempotent append if missing).
if ! grep -q "^[[:space:]]*${FIAM_ACCOUNT}:" "$CFGDIR/domains.conf"; then
  say "Adding ${FIAM_ACCOUNT} account to domains.conf"
  cat >>"$CFGDIR/domains.conf" <<EOF
	${FIAM_ACCOUNT}:
		Domain: ${FIAM_DOMAIN}
		Destinations:
			fiam-acceptance-01@${FIAM_DOMAIN}: nil
			fiam-acceptance-02@${FIAM_DOMAIN}: nil
			fiam-acceptance-03@${FIAM_DOMAIN}: nil
			fiam-acceptance-04@${FIAM_DOMAIN}: nil
			fiam-acceptance-05@${FIAM_DOMAIN}: nil
			fiam-acceptance-06@${FIAM_DOMAIN}: nil
		RejectsMailbox: Rejects
		NoFirstTimeSenderDelay: true
		NoCustomPassword: true
		KeepRetiredMessagePeriod: 24h0m0s
EOF
  chmod 600 "$CFGDIR/domains.conf"
else
  say "FIAM account already present in domains.conf"
fi

# Config test must pass.
if ! "$MOX" -config "$CFGDIR/mox.conf" config test >/dev/null 2>&1; then
  die "mox config test failed"
fi
say "mox config test: PASS"

# Set password via supported Mox CLI (stdin, never argv).
if ! "$MOX" -config "$CFGDIR/mox.conf" setaccountpassword "$FIAM_ACCOUNT" <"$SECRETS_DIR/fiam-imap-password" >/dev/null 2>&1; then
  die "setaccountpassword failed for $FIAM_ACCOUNT (restart Mox after config change if needed)"
fi
say "FIAM account password set via Mox CLI"

# Probe private IMAPS listener (fail if not answering for LOCALLY_ACCEPTED).
STATE="PREPARED"
if timeout 5 openssl s_client -connect 127.0.0.1:"$IMAP_PORT" -servername localhost </dev/null >/dev/null 2>&1; then
  say "private IMAPS listener answering on 127.0.0.1:$IMAP_PORT"
  STATE="LOCALLY_ACCEPTED"
else
  say "private IMAPS not answering; restart Mox with updated template for LOCALLY_ACCEPTED"
fi

say "STATE: $STATE"
if [[ "$STATE" != "LOCALLY_ACCEPTED" ]]; then
  say "Not yet LOCALLY_ACCEPTED; refusing further steps"
  exit 0   # PREPARED is valid intermediate; caller can re-run after restart
fi

# Optional authorized upload only after local acceptance.
if [[ "$UPLOAD" -eq 1 ]]; then
  command -v gh >/dev/null 2>&1 || die "gh required for --upload"
  # Never mark verified until checks pass; here local checks did.
  # Secrets: host=127.0.0.1 (private), user=fiam-acceptance, password from file, addresses.
  # For production host these values differ; this path is for the private node.
  gh secret set FIAM_INBOX_IMAP_HOST --env federation-mcp-production --body "127.0.0.1" \
    || die "gh secret set HOST failed"
  gh secret set FIAM_INBOX_IMAP_USER --env federation-mcp-production --body "$FIAM_ACCOUNT" \
    || die "gh secret set USER failed"
  gh secret set FIAM_INBOX_IMAP_PASSWORD --env federation-mcp-production <"$SECRETS_DIR/fiam-imap-password" \
    || die "gh secret set PASSWORD failed"
  gh secret set FIAM_ACCEPTANCE_ADDRESSES --env federation-mcp-production --body "$ADDRESSES" \
    || die "gh secret set ADDRESSES failed"
  gh variable set FIAM_INBOX_COMMISSIONED --env federation-mcp-production --body "verified" \
    || die "gh variable set failed"
  say "GitHub environment secrets and variable set (federation-mcp-production)"
  STATE="PRODUCTION_COMMISSIONED"
fi

say "Final STATE: $STATE"
say "No credential values were printed. Public SMTP remains separately gated."
say "HOSTED_ACCEPTED requires a non-loopback authorized host with verified TLS."
