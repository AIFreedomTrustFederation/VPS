#!/usr/bin/env bash
# AIFT Sovereign Mail S0.13 — private FIAM acceptance mailbox commissioning.
# Idempotent. Only advances states on actual checks and matching receipts.
# Canonical acceptance is ops/mail/scripts/aift-mail-s05-acceptance.sh
# (AIFT_QA_REF must be the exact candidate SHA).
# Coordinates exclusively through VPS PR #78.
#
# States:
#   PREPARED                      config + account password set
#   ISOLATED_PROTOCOL_ACCEPTED    matching S0.5 receipt (LOCAL_ISOLATED_PROTOCOL_ONLY)
#   LOCALLY_ACCEPTED              authenticated IMAP on the intended mailbox
#   HOSTED_ACCEPTED               authorized remote execution reached and tested the mailbox
#   PRODUCTION_COMMISSIONED       all production requirements + independent verification
#
# Never prints credentials. Never uploads loopback unless AIFT_ALLOW_LOOPBACK_UPLOAD=1.
# Never mutates secrets when the commissioning flag cannot be reliably determined.
# On any secret upload failure the verified flag is left unset so a retry is safe.
# Explicitly targets AIFreedomTrustFederation/www.aifreedomtrust.com.
# Fails closed. Public SMTP remains gated.
#
# Usage:
#   AIFT_QA_REF=<40-hex-sha> bash ops/mail/scripts/aift-mail-commission-fiam.sh [--upload]
set -euo pipefail
umask 077

say() { printf '[AIFT mail commission] %s\n' "$*"; }
die() { printf '[AIFT mail commission] ERROR: %s\n' "$*" >&2; exit 1; }

UPLOAD=0
[[ "${1:-}" == "--upload" ]] && UPLOAD=1
REPO="AIFreedomTrustFederation/www.aifreedomtrust.com"
ENV_NAME="federation-mcp-production"
CANDIDATE="${AIFT_QA_REF:-}"
[[ "$CANDIDATE" =~ ^[0-9a-f]{40}$ ]] || die "AIFT_QA_REF must be the exact 40-hex candidate SHA"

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

[[ "$IMAP_PORT" =~ ^[0-9]+$ ]] || die "IMAP port must be integer"
(( IMAP_PORT >= 1 && IMAP_PORT <= 65535 )) || die "IMAP port out of range"

CFGDIR=""
if [[ -d "$HOME/.aift-sacramento-node-001/mail/loopback" ]]; then
  CFGDIR="$HOME/.aift-sacramento-node-001/mail/loopback"
elif [[ -d "${AIFT_MAIL_LOOPBACK_DIR:-}" ]]; then
  CFGDIR="$AIFT_MAIL_LOOPBACK_DIR"
fi
[[ -n "$CFGDIR" && -f "$CFGDIR/domains.conf" ]] || die "domains.conf not found"

if ! grep -q "^[[:space:]]*${FIAM_ACCOUNT}:" "$CFGDIR/domains.conf"; then
  say "Adding ${FIAM_ACCOUNT} account"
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

# --- bind to executed S0.5 receipt; compare hashes against trusted artifacts ---
EVIDENCE_DIR="${AIFT_MAIL_EVIDENCE_DIR:-$HOME/.aift-mail-evidence}"
export CANDIDATE
export EVIDENCE_DIR
export AIFT_MOX_BIN
if [[ -d "$EVIDENCE_DIR" ]]; then
  if python3 - <<'PY'; then
import hashlib, json, os, sys, pathlib, datetime
ref = os.environ["CANDIDATE"]
d = pathlib.Path(os.environ["EVIDENCE_DIR"])
max_age_hours = int(os.environ.get("AIFT_RECEIPT_MAX_AGE_HOURS", "168"))
now = datetime.datetime.now(datetime.timezone.utc)
REQUIRED_CHECKS = {
    "Exact candidate SHA provided",
    "Pinned candidate commit verified",
    "TLS certificate and hostname verification enabled",
    "UIDPLUS advertised by actual server",
    "SELECT succeeds and UIDVALIDITY is positive for both accounts",
    "All six messages have distinct UIDs",
    "Cross-account mailbox isolation verified",
    "UID-specific expunge removed only target",
    "Untrusted certificate rejected",
    "Incorrect credentials rejected",
}
def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
# Trusted artifacts, when present in the working tree or via AIFT overrides.
trusted = {}
template = os.environ.get("AIFT_TRUSTED_DOMAIN_TEMPLATE")
if template and os.path.isfile(template):
    trusted["candidateDomainTemplateSha256"] = sha256(template)
harness = os.environ.get("AIFT_TRUSTED_HARNESS")
if harness and os.path.isfile(harness):
    trusted["harnessSha256"] = sha256(harness)
moxbin = os.environ.get("AIFT_MOX_BIN")
if moxbin and os.path.isfile(moxbin):
    trusted["moxBinarySha256"] = sha256(moxbin)
for p in sorted(d.glob("s05-*.json"), reverse=True):
    try:
        r = json.loads(p.read_text())
    except Exception:
        continue
    if r.get("candidateCommit") != ref or r.get("candidateRequested") != ref:
        continue
    if r.get("result") != "PASS" or r.get("cleanup") != "PASS":
        continue
    if r.get("scope") != "LOCAL_ISOLATED_PROTOCOL_ONLY":
        continue
    if r.get("passedChecks", 0) < 40:
        continue
    if not (r.get("candidateDomainTemplateSha256") and r.get("harnessSha256") and r.get("moxBinarySha256")):
        continue
    # When trusted artifacts are available, the receipt hashes must match them.
    mismatch = False
    for key, expected in trusted.items():
        if r.get(key) != expected:
            mismatch = True
            break
    if mismatch:
        continue
    uv = r.get("uidValidity")
    if not isinstance(uv, int) or uv <= 0:
        continue
    checks = {c.get("name"): c.get("status") for c in r.get("checks", []) if isinstance(c, dict)}
    if not all(checks.get(name) == "PASS" for name in REQUIRED_CHECKS):
        continue
    finished = r.get("finishedAt")
    if not finished:
        continue
    try:
        ft = datetime.datetime.fromisoformat(finished.replace("Z", "+00:00"))
        if ft > now:
            continue
        age = (now - ft).total_seconds() / 3600
        if age > max_age_hours:
            continue
    except Exception:
        continue
    print(p.name)
    sys.exit(0)
sys.exit(1)
PY
    STATE="ISOLATED_PROTOCOL_ACCEPTED"
    say "STATE: $STATE (matching fresh S0.5 receipt; hashes match available trusted artifacts; required checks and positive UIDVALIDITY for $CANDIDATE)"
  else
    say "No matching fresh isolated-protocol receipt for $CANDIDATE; remaining at PREPARED"
  fi
else
  say "Evidence directory absent; isolated-protocol acceptance not claimed"
fi

# --- trusted IMAP verification (reuses UIDPLUS + UIDVALIDITY pattern) --------
verify_local_imap() {
  python3 - <<'PY' || return 1
import imaplib, ssl, os, sys
host = os.environ.get("AIFT_IMAP_HOST", "127.0.0.1")
port = int(os.environ.get("AIFT_IMAP_PORT", "1993"))
user = os.environ.get("AIFT_FIAM_ACCOUNT", "fiam-acceptance")
password = open(os.environ["AIFT_FIAM_PASSWORD_FILE"]).read().strip()
ca_file = os.environ.get("AIFT_IMAP_CA_FILE")
try:
    ctx = ssl.create_default_context()
    if ca_file:
        ctx.load_verify_locations(cafile=ca_file)
    m = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=10)
    m.login(user, password)
    status, caps = m.capability()
    if status != "OK" or not caps or b"UIDPLUS" not in b" ".join(caps).upper().split():
        sys.exit(2)
    status, _ = m.select("INBOX")
    if status != "OK":
        sys.exit(4)
    kind, vals = m.response("UIDVALIDITY")
    if kind != "UIDVALIDITY" or not vals or not vals[0] or not vals[0].isdigit() or int(vals[0]) <= 0:
        sys.exit(3)
    print("IMAP auth + trusted TLS + UIDPLUS + UIDVALIDITY OK", file=sys.stderr)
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
  say "STATE: $STATE (authenticated IMAP acceptance with trusted TLS and UIDVALIDITY passed)"
else
  say "Local IMAP acceptance on intended mailbox failed; current state remains $STATE"
  say "Provide AIFT_IMAP_CA_FILE for the authorized local certificate. Verification is never disabled."
fi

# --- read the gateway's inbox commissioning flag ------------------------------
# www.aifreedomtrust.com PR #123 moves the flag from the FIAM_INBOX_COMMISSIONED
# environment variable into the reviewed file
# .github/federation-mcp-candidate/commissioning.json ("fiamInbox"). Read the file
# on main first; only a 404 (file not on main yet) falls back to the variable.
# Any other error, or a value other than verified/pending, fails closed.
COMMISSIONING_PATH=".github/federation-mcp-candidate/commissioning.json"
read_inbox_flag() {
  local out rc=0
  out=$(gh api -H 'Accept: application/vnd.github.raw+json' \
    "repos/$REPO/contents/$COMMISSIONING_PATH?ref=main" --jq '.fiamInbox' 2>&1) || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    [[ "$out" == *"HTTP 404"* ]] || return 1
    out=$(gh variable get FIAM_INBOX_COMMISSIONED --env "$ENV_NAME" --repo "$REPO" 2>/dev/null) || return 1
    [[ -z "$out" ]] && out=pending
  fi
  [[ "$out" == "verified" || "$out" == "pending" ]] || return 1
  printf '%s\n' "$out"
}

# --- upload only after LOCALLY_ACCEPTED; fail closed if flag cannot be read --
# Any failure leaves the verified flag unset. A subsequent successful run can retry
# because the script refuses to replace secrets only when the flag is already verified.
if [[ "$UPLOAD" -eq 1 ]]; then
  if [[ "$STATE" != "LOCALLY_ACCEPTED" ]]; then
    die "refusing --upload: not LOCALLY_ACCEPTED"
  fi
  command -v gh >/dev/null 2>&1 || die "gh required"
  if ! existing=$(read_inbox_flag); then
    die "refusing secret mutation: commissioning flag cannot be reliably determined"
  fi
  if [[ "$existing" == "verified" ]]; then
    die "refusing to replace secrets while FIAM_INBOX_COMMISSIONED=verified"
  fi
  HOST="${AIFT_IMAP_HOST:-127.0.0.1}"
  if [[ "$HOST" == "127.0.0.1" || "$HOST" == "localhost" || "$HOST" == "::1" ]]; then
    if [[ "${AIFT_ALLOW_LOOPBACK_UPLOAD:-}" != "1" ]]; then
      die "refusing to upload loopback host to production environment"
    fi
  fi
  # Partial upload recovery: any failure aborts before the verified flag is set.
  # The operator may re-run --upload after correcting the failure; the flag remains unset.
  gh secret set FIAM_INBOX_IMAP_HOST --env "$ENV_NAME" --repo "$REPO" --body "$HOST" || die "HOST secret failed; verified flag left unset"
  gh secret set FIAM_INBOX_IMAP_USER --env "$ENV_NAME" --repo "$REPO" --body "$FIAM_ACCOUNT" || die "USER secret failed; verified flag left unset"
  gh secret set FIAM_INBOX_IMAP_PASSWORD --env "$ENV_NAME" --repo "$REPO" <"$SECRETS_DIR/fiam-imap-password" || die "PASSWORD secret failed; verified flag left unset"
  gh secret set FIAM_ACCEPTANCE_ADDRESSES --env "$ENV_NAME" --repo "$REPO" --body "$ADDRESSES" || die "ADDRESSES secret failed; verified flag left unset"
  gh secret set FIAM_INBOX_IMAP_PORT --env "$ENV_NAME" --repo "$REPO" --body "$IMAP_PORT" || die "PORT secret failed; verified flag left unset"
  say "Secrets uploaded to $REPO $ENV_NAME. Inbox flag left pending; it changes to verified only by a reviewed PR to $COMMISSIONING_PATH after real mailbox acceptance."
  say "Partial-upload recovery: any failure above left the verified flag unset; re-run --upload after correction."
fi

if [[ "${AIFT_REQUIRE_LOCAL_ACCEPTANCE:-}" == "1" && "$STATE" != "LOCALLY_ACCEPTED" ]]; then
  die "required local acceptance not reached (state=$STATE)"
fi

say "Final STATE: $STATE"
say "No credentials printed. Production commissioning remains gated on independent verification."
say "Canonical acceptance: bash ops/mail/scripts/aift-mail-s05-acceptance.sh (AIFT_QA_REF=$CANDIDATE)"
say "Historical 46/46 receipt remains valid only for its original candidate; it is not acceptance of later harness changes or of a permanent production installation."
say "Private authenticated connectivity and Hermes-coordinated supervision remain outstanding."
