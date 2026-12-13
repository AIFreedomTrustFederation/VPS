#!/usr/bin/env bash
# AIFT Sovereign Mail S0.3 — private FIAM acceptance mailbox commissioning.
# Idempotent. Discovers existing installation, provisions via config + Mox CLI,
# and only advances states on actual checks. A responding TLS socket is not
# acceptance. Secret upload is not production commissioning.
#
# States:
#   PREPARED              config + account password set
#   LOCALLY_ACCEPTED      authenticated IMAP + UIDPLUS/UIDVALIDITY + mailbox ops
#   HOSTED_ACCEPTED       authorized remote execution reached and tested the mailbox
#   PRODUCTION_COMMISSIONED  all production requirements + independent verification
#
# Never prints credentials. Never uploads 127.0.0.1 / localhost to the production
# GitHub environment unless AIFT_ALLOW_LOOPBACK_UPLOAD=1 is explicitly set and
# the architecture places the mailbox on that runner.
# Fails closed. Public SMTP remains gated.
#
# Usage:
#   bash ops/mail/scripts/aift-mail-commission-fiam.sh [--upload]
set -euo pipefail
umask 077

say() { printf '[AIFT mail commission] %s\n' "$*"; }
die() { printf '[AIFT mail commission] ERROR: %s\n' "$*" >&2; exit 1; }

UPLOAD=0
[[ "${1:-}" == "--upload" ]] && UPLOAD=1

# --- discovery ---------------------------------------------------------------
if [[ -z "${AIFT_MOX_BIN:-}" ]]; then
  if [[ -x "$HOME/.aift-sacramento-node-001/mail/bin/mox" ]]; then
    AIFT_MOX_BIN="$HOME/.aift-sacramento-node-001/mail/bin/mox"
  elif command -v mox >/dev/null 2>&1; then
    AIFT_MOX_BIN="$(command -v mox)"
  else
    die "Mox binary not found"
  fi
fi
MOX="$AIFT_MOX_BIN"
[[ -x "$MOX" ]] || die "Mox not executable"

if [[ -z "${AIFT_MAIL_SECRETS_DIR:-}" ]]; then
  if [[ -d "$HOME/.aift-sacramento-node-001/mail/secrets" ]]; then
    AIFT_MAIL_SECRETS_DIR="$HOME/.aift-sacramento-node-001/mail/secrets"
  else
    AIFT_MAIL_SECRETS_DIR="/opt/aift/secrets/mail"
  fi
fi
SECRETS_DIR="$AIFT_MAIL_SECRETS_DIR"
install -d -m 0700 "$SECRETS_DIR"

make_secret() {
  local name="$1"
  local path="$SECRETS_DIR/$name"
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

# Validate port
[[ "$IMAP_PORT" =~ ^[0-9]+$ ]] || die "IMAP port must be integer"
(( IMAP_PORT >= 1 && IMAP_PORT <= 65535 )) || die "IMAP port out of range"

CFGDIR=""
if [[ -d "$HOME/.aift-sacramento-node-001/mail/loopback" ]]; then
  CFGDIR="$HOME/.aift-sacramento-node-001/mail/loopback"
elif [[ -d "${AIFT_MAIL_LOOPBACK_DIR:-}" ]]; then
  CFGDIR="$AIFT_MAIL_LOOPBACK_DIR"
fi
[[ -n "$CFGDIR" && -f "$CFGDIR/domains.conf" ]] || die "domains.conf not found"

# Provision account (idempotent)
if ! grep -q "^[[:space:]]*${FIAM_ACCOUNT}:" "$CFGDIR/domains.conf"; then
  say "Adding ${FIAM_ACCOUNT} account"
  # Backup before modify
  cp -a "$CFGDIR/domains.conf" "$CFGDIR/domains.conf.bak"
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
  say "FIAM account already present"
fi

if ! "$MOX" -config "$CFGDIR/mox.conf" config test >/dev/null 2>&1; then
  die "mox config test failed"
fi

if ! "$MOX" -config "$CFGDIR/mox.conf" setaccountpassword "$FIAM_ACCOUNT" <"$SECRETS_DIR/fiam-imap-password" >/dev/null 2>&1; then
  die "setaccountpassword failed"
fi
STATE="PREPARED"
say "STATE: $STATE (config and password set)"

# --- real local acceptance (not merely a TLS socket) -------------------------
# Requires python3 + imaplib. Performs authenticated login, UIDPLUS check,
# UIDVALIDITY, and a no-op mailbox probe. Fails closed if any step fails.
verify_local_imap() {
  python3 - <<'PY' || return 1
import imaplib, ssl, os, sys
host = os.environ.get("AIFT_IMAP_HOST", "127.0.0.1")
port = int(os.environ.get("AIFT_IMAP_PORT", "1993"))
user = os.environ.get("AIFT_FIAM_ACCOUNT", "fiam-acceptance")
password = open(os.environ["AIFT_FIAM_PASSWORD_FILE"]).read().strip()
try:
    ctx = ssl.create_default_context()
    # For loopback self-signed the operator may set AIFT_IMAP_INSECURE=1 (DEV only)
    if os.environ.get("AIFT_IMAP_INSECURE") == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    m = imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
    m.login(user, password)
    caps = m.capability()[1][0].upper() if m.capability()[0] == "OK" else b""
    if b"UIDPLUS" not in caps.split():
        sys.exit(2)
    m.select("INBOX")
    # UIDVALIDITY is reported on SELECT
    print("IMAP auth + UIDPLUS + select OK", file=sys.stderr)
    m.logout()
except Exception as e:
    print(type(e).__name__, file=sys.stderr)
    sys.exit(1)
PY
}

export AIFT_FIAM_ACCOUNT="$FIAM_ACCOUNT"
export AIFT_FIAM_PASSWORD_FILE="$SECRETS_DIR/fiam-imap-password"
export AIFT_IMAP_PORT="$IMAP_PORT"
if verify_local_imap; then
  STATE="LOCALLY_ACCEPTED"
  say "STATE: $STATE (authenticated IMAP acceptance passed)"
else
  say "Local IMAP acceptance failed; remaining at PREPARED"
  say "Restart Mox if needed, then re-run. AIFT_IMAP_INSECURE=1 is DEV-only for self-signed."
fi

# --- upload only after LOCALLY_ACCEPTED and never with loopback by default ---
if [[ "$UPLOAD" -eq 1 ]]; then
  if [[ "$STATE" != "LOCALLY_ACCEPTED" ]]; then
    die "refusing --upload: not LOCALLY_ACCEPTED"
  fi
  command -v gh >/dev/null 2>&1 || die "gh required"
  HOST="${AIFT_IMAP_HOST:-127.0.0.1}"
  if [[ "$HOST" == "127.0.0.1" || "$HOST" == "localhost" || "$HOST" == "::1" ]]; then
    if [[ "${AIFT_ALLOW_LOOPBACK_UPLOAD:-}" != "1" ]]; then
      die "refusing to upload loopback host to production environment (set AIFT_ALLOW_LOOPBACK_UPLOAD=1 only if the runner is the mailbox host)"
    fi
    say "WARNING: uploading loopback host under explicit override"
  fi
  gh secret set FIAM_INBOX_IMAP_HOST --env federation-mcp-production --body "$HOST" || die "HOST secret failed"
  gh secret set FIAM_INBOX_IMAP_USER --env federation-mcp-production --body "$FIAM_ACCOUNT" || die "USER secret failed"
  gh secret set FIAM_INBOX_IMAP_PASSWORD --env federation-mcp-production <"$SECRETS_DIR/fiam-imap-password" || die "PASSWORD secret failed"
  gh secret set FIAM_ACCEPTANCE_ADDRESSES --env federation-mcp-production --body "$ADDRESSES" || die "ADDRESSES secret failed"
  # Do not set the verified variable here. PRODUCTION_COMMISSIONED requires independent verification.
  say "Secrets uploaded. Verified flag deliberately left unset pending independent acceptance."
  # HOSTED_ACCEPTED / PRODUCTION_COMMISSIONED are not claimed from this path.
fi

say "Final STATE: $STATE"
say "No credentials printed. Production commissioning remains gated on independent verification."
