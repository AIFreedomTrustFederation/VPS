# Federation mail runbook (Mox + signed relay)

Status: **code only. Nothing is installed, no host exists, no DNS is published.**
Every step below that buys, creates, publishes or sets a production secret is
marked with its authorization class and needs the founder's explicit go.

Module: `ops/mail/` (Compose, relay, Mox config templates, scripts).
Design source: the V45 Federation mail plan (FIAM-INFRA-01/02, ledger issue
`AIFreedomTrustFederation/www.aifreedomtrust.com#82`).

```text
Gateway Worker (FetchEmailSender, HMAC x-aift-signature)
   │ HTTPS, DNS-only name, TLS terminated on OUR host (Cloudflare never sees bodies)
   ▼
relay.mail.aifreedomtrust.com:443 ── Mox webserver (ACME cert) ── WebForward ^/v1/send$
   ▼
127.0.0.1:8787 aift-mail-relay  (verify, replay, policy, caps, suppression, kill switch)
   │ loopback, basic auth
   ▼
127.0.0.1:1080 Mox webapi Send ──► Mox queue ──► SMTP :25 to recipient MX (DKIM signed)
   ▲                                   │
   └── POST /internal/mox-webhook ◄────┘ delivered / failed / suppressed / delayed
```

## 1. What the relay enforces (all covered by `ops/mail/relay/test`)

| Control | Behaviour |
|---|---|
| Signature | `x-aift-signature: t=<unix>,v1=<hex>`, HMAC-SHA256 over `${t}.${rawBody}`, identical to the gateway's `signWebhook` (tested against a byte-pinned copy of the gateway's `email.mjs`). Constant-time compare. Current + next secret accepted for rotation. `401` on failure. |
| Timestamp window | 300 s in the past, 60 s in the future. `401 signature_stale/future`. |
| Replay cache | SHA-256 of each accepted `v1` kept 10 minutes, persisted in the state file (survives restarts). `409 replay`. |
| Single recipient / sender | `to` must be one plain address (no lists, commas, display names). `from` must be byte-identical to `MAIL_FROM`. `422`. |
| Link allowlist | Every link must be `https` under `MAIL_PUBLIC_BASE_URL` (same origin and path prefix, no userinfo); 1–2 links; no other schemes or bare domains; plain text only; subject ≤160 chars without control characters; text ≤4000 chars; no extra fields. `422`. |
| Per-recipient caps | 60 s spacing, 5/hour, 10/day, keyed by HMAC of the address. `429`. |
| Warm-up budget | UTC-day cap: days 0–6 → 10, 7–13 → 30, 14–20 → 100, 21–34 → 300, then `MAIL_DAILY_CAP_MAX`. No `MAIL_WARMUP_START` → 10/day; before the start date → 0. `429 daily_cap`. Mox's own `MaxOutgoingMessagesPerDay` is a second ceiling. |
| Expiry | Hand-offs still undelivered after 45 minutes are marked `expired` (links die at 30). `scripts/aift-mail-expire-queue.sh --apply` drops them from Mox's queue. A late `delivered` is counted. |
| Suppression | Mox `suppressed` events and permanent `failed` events (5xx, `5.x.x`, or `Suppressing`) suppress the address hash. Later sends to it answer `202` without delivery, so the gateway stays enumeration-resistant. Mox keeps its own suppression list too. |
| Kill switch | `MAIL_RELAY_DISABLED=1` or the file `relay-state/KILL` → every send `503`; the gateway then fails closed. |
| No body logging | An allowlist logger can only print fixed field names with `[A-Za-z0-9_.:-/]` values; subject, text, links, addresses and Mox error text cannot be logged. The state file holds hashes only. A canary test drives every path and proves the canary reaches Mox but no log, output, state file or response. |
| Hand-off | `POST http://127.0.0.1:1080/webapi/v0/Send`, form field `request` = JSON, HTTP basic auth (FromID login). `502` to the gateway if Mox fails; Mox error text is never forwarded. |

Gateway compatibility: `FetchEmailSender` treats any 2xx as sent, times out at
10 s, and never retries. The relay answers `202` after Mox has queued the message.

## 2. Host requirements (A3: purchase, founder go required)

- One VM with a static public IPv4, **outbound port 25 open** (or unblockable),
  and a **PTR record we can set** to `mail.aifreedomtrust.com`.
- 1–2 vCPU, 2 GB RAM, 20 GB+ disk, Debian 12/13 or Ubuntu 24.04, Docker Engine + Compose v2.
- Encrypted disk or volume for `/opt/aift/mail` (Mox's queue holds bodies until delivery).
- Not the Android/Termux node (`sacramento-node-001`): no static IP, no PTR, no port 25.
- Providers excluded or slow for port 25: DigitalOcean, GCP, Azure (blocked);
  AWS (request form); Hetzner (unblock request after about a month and a paid invoice);
  Linode (ticket). Scaleway: unblock in the console after identity verification.

## 3. Install (A2 on the new host; nothing here runs from GitHub)

```sh
# 0. As root on the new host. Repo checkout at /opt/aift/repos/VPS (read-only use).
cd /opt/aift/repos/VPS
install -d -m 0750 /opt/aift/mail /opt/aift/mail/mox /opt/aift/mail/mox/config /opt/aift/mail/mox/data /opt/aift/mail/mox/web
install -d -m 0700 -o 10001 -g 10001 /opt/aift/mail/relay-state

# 1. Verify and record image digests (never use :latest).
#    Mox v0.0.17 index digest observed 2026-12-08 from r.xmox.nl:
#    sha256:8889e7b48fdd5b0b07b51dd11a6d06536334ec442652f2ffb1e1df3a9d45074e
#    Re-check before use: docker buildx imagetools inspect r.xmox.nl/mox:v0.0.17
#    Do the same for node:22-alpine.
export AIFT_MOX_IMAGE_DIGEST=sha256:...   AIFT_NODE_IMAGE_DIGEST=sha256:...
export AIFT_MAIL_ROOT=/opt/aift/mail AIFT_MAIL_SECRETS_DIR=/opt/aift/secrets/mail
export AIFT_MAIL_FROM='Booksmith AI <no-reply@mail.aifreedomtrust.com>'
export AIFT_MAIL_PUBLIC_BASE_URL='https://booksmith.aifreedomtrust.com'   # = gateway EMAIL_PUBLIC_BASE_URL
export AIFT_MOX_WEBAPI_LOGIN=no-reply@mail.aifreedomtrust.com
# Keep these in /opt/aift/mail/.env (0600) for later compose commands.

# 2. Create a host user for Mox, then generate Mox config + DKIM keys ON THE HOST.
useradd --system --home /opt/aift/mail/mox --shell /usr/sbin/nologin mox
docker compose -f ops/mail/compose.yml run --rm mox \
  mox quickstart -hostname mail.aifreedomtrust.com no-reply@mail.aifreedomtrust.com "$(id -u mox)"
#    Save the printed DNS records and admin password to the secrets dir (0600),
#    not to a terminal log or ticket. Quickstart creates two RSA-2048 DKIM
#    selectors (<year>a, <year>b) and signs with <year>a (verified in Mox source).

# 3. Add the Ed25519 selector (dual-sign), generated on the host:
docker compose -f ops/mail/compose.yml run --rm mox sh -c \
  'mox dkim gened25519 > config/dkim/<sel>._domainkey.mail.aifreedomtrust.com.ed25519.privatekey.pkcs8.pem'

# 4. Secrets for the relay (never printed):
ops/mail/scripts/aift-mail-secrets-init.sh /opt/aift/secrets/mail

# 5. Merge ops/mail/mox/mox.conf.template and domains.conf.template into the
#    generated config (TAB indentation), filling placeholders on the host:
#    {{PUBLIC_IP4}}, {{WEBHOOK_TOKEN}} (from mox-webhook-token), {{RSA_SELECTOR}},
#    {{ED25519_SELECTOR}}, {{MTASTS_POLICY_ID}}. Then:
docker compose -f ops/mail/compose.yml run --rm mox mox config test
#    Set the webapi password from the secret file (stdin, not argv):
#    mox setaccountpassword no-reply < /opt/aift/secrets/mail/mox-webapi-password
#    (run inside the container with the secrets file mounted, or via the admin UI over SSH tunnel).

# 6. Firewall: allow only what mail needs. Host networking => ufw is authoritative.
ufw allow 25/tcp && ufw allow 80/tcp && ufw allow 443/tcp && ufw status verbose
#    Port 25 is an explicit exception to docs/security-baseline.md (22/80/443),
#    required to send and receive mail. 465/587/993 stay closed (disabled in mox.conf).

# 7. Start.
docker compose -f ops/mail/compose.yml up -d --build
docker compose -f ops/mail/compose.yml ps
ops/mail/scripts/aift-mail-killswitch.sh on      # keep sending disabled until DNS + warm-up go
```

**First start, UNVERIFIED items** (check logs and adjust, then record the result):
`read_only: true` and the `cap_add` set on the Mox service; Mox with domain and
hostname both `mail.aifreedomtrust.com`; the merged account settings for
`no-reply` (quickstart names the account after the localpart, verified in source). If Mox refuses to start, fix the config first; only
relax hardening as a last resort and note it in the ledger.

Expiry job (host cron/systemd timer, every 5 minutes, after a dry run):
`*/5 * * * * root AIFT_MAIL_COMPOSE_FILE=/opt/aift/repos/VPS/ops/mail/compose.yml /opt/aift/repos/VPS/ops/mail/scripts/aift-mail-expire-queue.sh --apply`

## 4. DNS records to publish (A2, Cloudflare, all DNS-only / grey cloud)

`IP4` = the new host's IPv4. Use the exact DKIM values Mox printed.

| Type | Name | Value |
|---|---|---|
| A | `mail` | `IP4` |
| AAAA | `mail` | only after an IPv6 PTR exists |
| MX | `mail` | `10 mail.aifreedomtrust.com.` |
| TXT | `mail` | `v=spf1 ip4:IP4 ~all` (→ `-all` after verification) |
| TXT | `<year>a._domainkey.mail` | RSA public key from quickstart |
| TXT | `<year>b._domainkey.mail` | RSA standby key from quickstart |
| TXT | `<sel>._domainkey.mail` | Ed25519 public key (`mox dkim txt`) |
| TXT | `_dmarc.mail` | `v=DMARC1; p=none; rua=mailto:dmarcreports@mail.aifreedomtrust.com; fo=1; adkim=s; aspf=s` |
| TXT | `_mta-sts.mail` | `v=STSv1; id=<MTASTS_POLICY_ID>` |
| A | `mta-sts.mail` | `IP4` |
| TXT | `_smtp._tls.mail` | `v=TLSRPTv1; rua=mailto:tlsreports@mail.aifreedomtrust.com` |
| A | `relay.mail` | `IP4` (relay endpoint; Mox gets its ACME cert) |
| CAA (optional) | `mail`, `mta-sts.mail`, `relay.mail` | `0 issue "letsencrypt.org"` |
| PTR | at the provider | `IP4` → `mail.aifreedomtrust.com` (must match the A record) |

Never proxy (orange-cloud) these names: the proxy does not carry SMTP and would
terminate TLS for the relay at Cloudflare, which the design forbids.

## 5. Provider requests (A2/A3, founder)

- **Port 25:** Scaleway: Console → Instances → Security → enable SMTP after
  identity verification. Hetzner: support request after the account is about a
  month old with a paid invoice. State the use: "transactional sign-up / password
  reset mail for our own service, ~10–300/day, DKIM/SPF/DMARC, no marketing".
- **PTR:** set reverse DNS of `IP4` to `mail.aifreedomtrust.com` in the provider
  console (Scaleway: flexible IP → reverse; Hetzner: Primary IP → reverse DNS).
- Check `IP4` against Spamhaus/other DNSBLs from the new host before warm-up; ask
  for a new IP if listed.

## 6. Gateway wiring (A2, founder go; no change in this branch)

Worker settings: `EMAIL_WEBHOOK_URL=https://relay.mail.aifreedomtrust.com/v1/send`,
`EMAIL_WEBHOOK_SECRET` = contents of `relay-hmac-secret` (set with
`wrangler secret put` from the file, never echoed), `EMAIL_FROM` = exactly
`AIFT_MAIL_FROM`, `EMAIL_PUBLIC_BASE_URL` = exactly `AIFT_MAIL_PUBLIC_BASE_URL`.
Optional: `EMAIL_WEBHOOK_TOKEN` + a relay `MAIL_RELAY_BEARER_TOKEN_FILE` for a
second factor.

## 7. Verification before any real user

1. `curl -fsS http://127.0.0.1:8787/healthz` on the host; `curl -sI https://relay.mail.aifreedomtrust.com/v1/send` from outside answers (405/401-class, valid cert); `/internal/mox-webhook` and `/healthz` are **404** from outside.
2. `mox config test`, `mox dnscheck`-style checks in the Mox admin UI (over SSH tunnel): SPF, DKIM, DMARC, MTA-STS, TLS-RPT, PTR all green.
3. Send to seed mailboxes (Gmail, Outlook, Yahoo, Proton) with the kill switch off for one test window: SPF=pass, DKIM=pass (RSA), DMARC=pass, TLS used. Record headers in evidence, never the link.
4. Bounce test: send to a non-existent mailbox at a seed domain → relay counter `hook_failed`, address suppressed, next send `202` with no Mox call.
5. Canary on the host: one real send whose link contains a random canary; `grep -r` the canary over `docker compose logs`, `/opt/aift/mail/relay-state`, and journald → no hits (Mox's queue/retired store is the only place it may exist until cleanup).
6. Kill switch on → gateway shows `email_send_failed`; off → recovers.

## 8. Warm-up

Set `AIFT_MAIL_WARMUP_START=<first real day, UTC>` and restart the relay.
The relay enforces the caps; the operator watches and may hold a step.

| Days | Cap/day | Continue only if |
|---|---|---|
| 0–6 | 10 | All seed tests pass; no DNSBL listing |
| 7–13 | 30 | Bounce < 2%, no complaints, no deferral spikes |
| 14–20 | 100 | Same, plus Gmail Postmaster Tools reputation not "bad" |
| 21–34 | 300 | Same; then SPF `-all`, DMARC `quarantine pct=25`, MTA-STS `enforce` (each A2) |
| 35+ | `MAIL_DAILY_CAP_MAX` | Raise Mox `MaxOutgoingMessagesPerDay` to match |

If a step fails: hold the cap (set `AIFT_MAIL_WARMUP_START` later), investigate, never jump.

## 9. Rollback

| Situation | Action | Undo |
|---|---|---|
| Any doubt about sending | `aift-mail-killswitch.sh on` (gateway fails closed) | `off` |
| Stop accepting from the gateway entirely | Unset `EMAIL_WEBHOOK_URL` in the Worker (A2) | Set it again |
| Bad message in queue | `aift-mail-expire-queue.sh` (dry run) then `--apply`; or `mox queue hold` | `mox queue unhold` |
| Relay bug | `docker compose … stop relay`; previous image tag/commit, `up -d --build` | redeploy |
| Policy too strict (MTA-STS) | Publish `mode: none` with a bumped id; wait out `max_age` before removing records | re-publish |
| DMARC too strict | Step back one level (`reject`→`quarantine`→`none`) | step forward |
| Abandon the host | Kill switch, unset Worker URL, remove `relay.mail`, `mta-sts.mail`, `mail` records (MX last, after `max_age`), then destroy the VM; keep the DKIM private keys only if the selectors stay published | — |

State to back up: `/opt/aift/mail/mox/config` (incl. DKIM private keys, 0600,
encrypted backup only), `/opt/aift/mail/mox/data`, `/opt/aift/secrets/mail`.
`relay-state` can be lost safely (caps reset, suppression re-learned from Mox).
