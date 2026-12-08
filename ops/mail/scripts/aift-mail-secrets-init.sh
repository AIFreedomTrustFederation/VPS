#!/usr/bin/env bash
# Creates the relay's secret files on the mail host. Never prints a secret.
# Refuses to overwrite existing files (rotation is a separate, deliberate step).
# Usage: sudo ops/mail/scripts/aift-mail-secrets-init.sh [/opt/aift/secrets/mail]
set -euo pipefail
umask 077
dir="${1:-/opt/aift/secrets/mail}"
relay_uid="${AIFT_MAIL_RELAY_UID:-10001}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "run as root (needs to chown secret files to uid ${relay_uid})" >&2
  exit 1
fi
command -v openssl >/dev/null || { echo "openssl is required" >&2; exit 1; }

install -d -m 0700 -o root -g root "$(dirname "$dir")"
install -d -m 0750 -o root -g "$relay_uid" "$dir"

make_secret() {
  local path="$dir/$1"
  if [[ -e "$path" ]]; then
    echo "exists, left unchanged: $path"
    return 0
  fi
  openssl rand -hex 32 >"$path"
  chown "$relay_uid:$relay_uid" "$path"
  chmod 0600 "$path"
  echo "created: $path (0600, uid $relay_uid)"
}

make_secret relay-hmac-secret      # shared with the gateway Worker as EMAIL_WEBHOOK_SECRET
make_secret relay-hash-key         # local only: keys recipient hashes in relay state
make_secret mox-webhook-token      # local only: Mox -> relay webhook bearer
make_secret mox-webapi-password    # local only: relay -> Mox webapi basic auth

cat <<'NOTE'
Next (see docs/federation-mail-runbook.md):
  * Set the Mox account password from mox-webapi-password (mox setaccountpassword reads stdin).
  * Put mox-webhook-token into domains.conf OutgoingWebhook Authorization on the host.
  * relay-hmac-secret goes to the gateway Worker as EMAIL_WEBHOOK_SECRET (A2, founder go).
No secret value was printed.
NOTE
