# Federation mail runbook (Mox + signed relay)

Status: **local DEV/TEST operation evidenced; public mail production remains unverified and unauthorized.** Founder-supplied physical Termux bootstrap at commit `619dcb42` passed 6/6 stages and 14/14 loopback checks on 2026-12-08. This is historical local evidence, not confirmation that the service is currently running or that public SMTP, production DNS, reboot recovery, or independent acceptance have passed. Subsequent dialog fixes at `607516c6` require physical retest. See the [V46 network architecture](federation-network-architecture.md).
Every step below that buys, creates, publishes or sets a production secret is
marked with its authorization class and needs the founder's explicit go.

> **Superseding founder direction (2026-12-08 PT):** sovereign Mox + signed relay is now the first production infrastructure priority. Cloudflare free mail is a limited transitional pilot/optional fallback, not the required primary transport. Retain existing candidate work and locks. A public SMTP host must pass network, DNS, deliverability, security and recovery acceptance; a second enrolled physical node provides recovery proof before declaring distributed operation. See [release boundaries](federation-network-architecture.md#federation-communications-release-boundaries--sovereign-infrastructure-first). No new spending, DNS or secret changes are granted by this document.

Module: `ops/mail/` (Compose, relay, Mox config templates, scripts, and `ops/mail/termux/` for the phone).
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
- The Android/Termux node (`sacramento-node-001`) cannot be this host (no static IP, no PTR, no inbound port 25), but it runs the same relay and Mox for loopback/dev tests: section 10. The layer is portable: section 11.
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
export AIFT_MAIL_FROM='AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>'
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

## 6a. Passwordless program identities (FIAM-NATIVE-MAIL-001; built, not deployed)

`POST /v1/workload/send` lets an enrolled Federation program send mail with its own
Ed25519 key. There is no shared secret, mailbox password, GitHub secret or external
identity provider. The gateway's HMAC route is unchanged.

| Property | Behaviour |
|---|---|
| Private key | Generated on the program's own node, 0600, never sent or printed. |
| Registry | Public keys only. Read on every request, so a revocation needs no restart. Any invalid entry refuses the whole file (`503`). |
| Authority | Each identity has one exact sender, one link base, one scope and its own daily cap. All existing policy, caps, suppression and the kill switch still apply. |
| Request | Method, path, relay audience, identity, key, time, nonce and body digest are signed. Replays get `409`; every authentication failure gets the same `401`. |
| Key lifetime | At most 180 days (default 90). Rotate by enrolling a second key, then revoking the first. |

```sh
W=ops/mail/scripts/aift-mail-workload.mjs
# On the program's node. entry.json is public; mail-key.pem never leaves the node.
node $W keygen --key-file mail-key.pem --id booksmith \
  --repository AIFreedomTrustFederation/booksmith-ai \
  --from "Booksmith AI <booksmith@mail.aifreedomtrust.com>" \
  --base-url https://booksmith.aifreedomtrust.com > entry.json
# On the mail node: review entry.json, then enrol it.
node $W enroll --registry /opt/aift/mail/workloads/registry.json --entry-file entry.json
node $W check  --registry /opt/aift/mail/workloads/registry.json
node $W revoke --registry /opt/aift/mail/workloads/registry.json --id booksmith [--kid KID]
```

Turn it on with `AIFT_MAIL_WORKLOAD_REGISTRY_FILE=/etc/aift-mail-workloads/registry.json`
(empty = the route does not exist). Limits to respect:

- **Audience:** set a different `AIFT_MAIL_WORKLOAD_AUDIENCE` on every relay node. Replay
  state is local to a node, so two nodes sharing one audience could each accept a request once.
- **Not public:** Mox's `WebHandlers` forwards only `/v1/send`. This route is reachable on
  loopback (or a private Federation link) until a separate change exposes it.
- **Mox:** each sender address must also be a destination of the `no-reply` account, or Mox
  refuses the From. Not yet exercised against a real Mox.
- **Addresses use `mail.aifreedomtrust.com`**, not the apex: the apex MX serves the
  Cloudflare pilot, and the subdomain lets native mail go live without disturbing it.
- **Enrolment is an operator decision.** A repository cannot enrol itself.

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

## 10. Termux on the phone (`sacramento-node-001`): dev/test node, no Docker, no root

Decision (owner, 2026-12-08): no server purchase for now. The Federation VPS layer
is provider-agnostic, and the founder starts it from Termux on his Android phone.
Everything is under `ops/mail/termux/` (see its `README.md` for the file list).

### What works on the phone, and what cannot

| Works | Cannot, and why |
|---|---|
| The signed relay (HMAC, replay, policy, caps, kill switch), unchanged | Binding ports below 1024 (25, 80, 443, 465, 587, 993): Android gives apps no `CAP_NET_BIND_SERVICE` without root. Mox listens on **high loopback ports** only: SMTP 1025, HTTP 1080, metrics 1081 (relay 8787) |
| Mox sending path (webapi `Send`, queue, DKIM signing) | Receiving mail from the internet (inbound 25): impossible without root or a port forward on a host that has a public address |
| **Loopback mode**: Mox delivers only to a local mailbox on the phone; the whole Worker→relay→Mox path is proven end to end | Mobile data sits behind carrier-grade NAT (CGNAT): no inbound connections, a shared and changing address, no PTR we control, poor sender reputation |
| `preflight`: tells you honestly whether this phone could ever deliver | The gateway Worker reaching the phone: nothing public listens. The Worker would need a tunnel (A2, not done). Loopback mode simulates the Worker with the byte-pinned `FetchEmailSender` test fixture instead |
| Live (outbound-only) mode, **gated** by a fresh `CAN DELIVER DIRECTLY` verdict | Boot autostart: none. Termux is started by hand; `termux-wake-lock` + `nohup` keep it alive while Android allows it |

Expected preflight result on a phone: **DEV/TEST NODE ONLY** (port 25 is usually
blocked outbound on mobile, the address is CGNAT, and there is no PTR). That is
fine: loopback mode is the point. Real delivery needs section 11.

### Commands, in order (Termux; nothing needs root; nothing leaves the phone in step 3-5)

```bash
# 1. One-time: git, then the repo on the feature branch (no PR exists yet)
pkg update -y && pkg install -y git
git clone --branch feat/federation-mail-relay https://github.com/AIFreedomTrustFederation/VPS.git ~/VPS
cd ~/VPS
# 2. Install: pkg deps, Node 22+, Mox v0.0.17 built from source on the phone
#    (Android needs PIE), secret files (0600). Safe to re-run: secrets are kept,
#    a bad Mox binary is replaced. The on-device build can take a few minutes.
bash ops/mail/termux/aift-mail-termux-install.sh
# 3. Preflight: read-only, sends no mail
bash ops/mail/termux/aift-mail-termux-preflight.sh
# 4. Start loopback mode (relay + Mox on 127.0.0.1)
bash ops/mail/termux/aift-mail-termux-start.sh loopback
# 5. Prove Worker -> relay -> Mox -> local mailbox, plus every rejection path
bash ops/mail/termux/aift-mail-termux-loopback-test.sh
# Anytime
bash ops/mail/termux/aift-mail-termux-status.sh
bash ops/mail/termux/aift-mail-termux-killswitch.sh on     # or off / status
bash ops/mail/termux/aift-mail-termux-stop.sh
```

Home is `~/.aift-sacramento-node-001/mail` (override with `AIFT_MAIL_HOME`):
`bin/mox`, `secrets/` (0700, files 0600, never printed), `logs/`, `run/`,
`relay-state/`, `loopback/`, `preflight.json`.

### First phone run (2026-12-08) and the Mox binary on Android

The founder ran the first version on the phone (Termux, Node v26.3.1, aarch64):

- **Install:** the gobuilds linux/arm64 Mox v0.0.17 downloaded and its SHA-256
  matched the pin, but running it failed with `"…/mail/bin/mox" has unexpected e_type: 2`.
- **Preflight:** worked as designed. Outbound port 25 timed out, the public address
  was a residential Xfinity (Comcast) address with an ISP-controlled PTR, no CGNAT. Verdict:
  **DEV/TEST NODE ONLY**.
- **`start loopback`:** failed with `mox localserve -initonly failed`, same cause.
- **Loopback test:** reported that loopback mode was not running.

**Root cause (confirmed on the box with `readelf`):** the official gobuilds
linux/arm64 binary is `EXEC` (ELF `e_type` 2, a static non-PIE executable) and asks
for the Linux loader `/lib/ld-linux-aarch64.so.1`. Android only runs
position-independent executables (`DYN`, `e_type` 3) through `/system/bin/linker64`.
The checksum was correct; the binary was simply built for Linux, not Android.

**Fix:** on Android (detected by `uname -o` = `Android`, or `$PREFIX` containing
`com.termux`) the installer now builds Mox **on the device**:

```bash
pkg install -y golang
env -u GOBIN GOPATH=<temp> GOOS=android GOARCH=arm64 CGO_ENABLED=0 GOFLAGS=-trimpath \
  go install -buildmode=pie github.com/mjl-/mox@v0.0.17
```

- `GOSUMDB` and `GOPROXY` stay at Go's defaults (`sum.golang.org`,
  `proxy.golang.org`), so every module download is checked against the public Go
  checksum database. The source is pinned to the tag `v0.0.17`.
- `GOBIN` is unset on purpose: `go install` refuses to write cross-compiled binaries
  into `GOBIN`.
- Cross-built on the box with these flags (`GOOS=android GOARCH=arm64`,
  `-buildmode=pie`, `-trimpath`, `CGO_ENABLED=0`), the result is `DYN` (PIE) with
  interpreter `/system/bin/linker64`, for both go1.27.3 and go1.27.4 (Termux ships
  golang 1.27.4). `GOOS=linux` with default build mode gives `EXEC`; `GOOS=linux`
  with `-buildmode=pie` gives `DYN` but the Linux loader, which Android lacks. So
  `GOOS=android` matters, not only `-buildmode=pie`.
- The installer prints the Go version and the ELF type, and **refuses** to install
  unless the binary is `DYN`, does not ask for a Linux loader, and `mox version`
  reports `v0.0.17`. It installs to the same `bin/mox`.
- Re-running is safe: existing secret files are kept, a good PIE binary is kept,
  and a bad one (for example the non-PIE gobuilds download) is replaced.
- Non-Android Linux keeps the pinned-checksum download path unchanged.
- Time and space on the phone: the build downloads the Go module and about 23
  dependencies (roughly 100 MB of module cache, plus a build cache) and compiles
  them. On the box it took about 16 s; on a phone expect **a few minutes, up to
  about 10-15** on a slower device. UNVERIFIED on the phone. Keep about 1 GB free.
- `start loopback` now prints Mox's own output when `localserve -initonly` fails
  (also saved in `logs/mox-init.log`).

### Second phone run (2026-12-08, after `2530cd6`)

- **Install:** the on-device Mox build succeeded. The cleanup step then printed
  thousands of `rm: cannot remove .../gobuild.XXXXXX/pkg/mod/...: Permission denied`
  lines: Go's module cache is read-only. Fixed: cleanup now runs
  `go clean -modcache` on that folder, then `chmod -R u+w` and `rm -rf`, quietly,
  and also removes `gobuild.*` folders left by earlier runs.
- **Start loopback:** succeeded (proot supplied resolv.conf; Mox and the relay came up).
- **Loopback test:** printed nothing, then Termux showed
  `[Process completed (signal 9) - press Enter]`: the session was killed.

**Loopback test, cause analysis.**
- *Self-kill: ruled out by code review.* The loopback test, stop and killswitch
  scripts contain no `pkill`, `killall`, `kill 0`, `kill -1` or process-group kill.
  The only `kill` calls are in the stop script and act on the single pid read from
  its pid file. The test itself only starts an HTTP sink inside its own Node process.
- *Android killing the session: most likely, not confirmed.* Since Android 12,
  Android's "phantom process killer" sends SIGKILL to an app's child processes
  (and can take the session with them) once there are more than 32 such processes
  across all apps, or when they use a lot of CPU. The mail layer adds several
  processes (proot, Mox, the relay, the test's Node). The exact reason is not known
  without a log; other Android killers (low-memory killer) also use SIGKILL.
  To confirm: connect the phone to a computer and run
  `adb logcat -d | grep -iE "phantom|lowmemorykiller|lmkd|kill"` soon after it happens.

**What to do next time it happens:** the test now prints a progress line before each
step (to stderr), so the last line shows how far it got. Then run
`bash ops/mail/termux/aift-mail-termux-status.sh`: it reports for Mox and the relay
whether the recorded pid is **alive**, **DEAD** (recorded but not running), or
reused by another program.

### Android background-process limit ("phantom process killer")

Symptoms: `[Process completed (signal 9) - press Enter]` in Termux, processes
disappearing. Sources: Termux issue
[termux-app#2366](https://github.com/termux/termux-app/issues/2366) and the
phantom-process documentation by agnostic-apollo
([Android-Docs](https://github.com/agnostic-apollo/Android-Docs/blob/master/en/docs/apps/processes/phantom-cached-and-empty-processes.md)).

**Automated (recommended on this phone, a Samsung SM-G781U1 on Android 13 / One UI 5.1,
which has no "Disable child process restrictions" toggle):** one command in Termux,
no computer needed:

```bash
cd ~/VPS && git pull && bash ops/mail/termux/aift-mail-termux-bootstrap.sh
```

`aift-mail-termux-bootstrap.sh` runs, in order: git pull (best-effort) ›
android-unlock (skipped if `--status` already shows the raised limit) › install ›
start loopback › loopback-test › status. It stops at the first failed step with a
clear message and ends with a PASS/FAIL summary per step. The full output is also
saved to `~/.aift-sacramento-node-001/mail/logs/bootstrap-<timestamp>.log` (0600,
IPv4 addresses and 6-digit codes scrubbed, 127.0.0.1 kept) and that path is printed
at the end, so it can be shared.

**Phone results after `c0c326ec` (Samsung S20 FE, Android 13):** the Settings intent
opened Wireless debugging. mDNS pairing-port detection failed both times, so the
port prompt was used. The 6-digit code was typed into the port prompt, and stale
port/code values from a closed popup caused
`error: protocol fault (couldn't read status message): Success` on every retry.
Fixed in this commit (below, items 3-5).

**Phone results at `619dcb42` (user-reported terminal output):** pairing succeeded
("Paired (via localhost)"). The connect step then failed: it printed
"could not connect with that port (attempt 1/3)" and "(attempt 2/3)", the
"ADB connect port" pop-up appeared, then "that looks like a pairing code", then
"ERROR: adb is not connected". A manual `adb connect localhost:<connect port>`
worked, and the bootstrap re-run passed every step (**BOOTSTRAP: PASS**, loopback
end-to-end 14/14). Cause in the script: the pop-up result was read with a greedy
pattern that took the *last* `"text"` in the JSON, so a stale nested `"text"` in
termux-dialog's `values` array (an earlier answer, e.g. the pairing code) could be
used instead of what was typed; and every pass through the connect prompt counted as
an attempt, even when nothing was entered. Fixed in this commit: the pop-up result
is parsed as JSON and only the top-level `text` is used; `code` -2 (cancelled /
dismissed) or empty text falls back to the Termux prompt; an empty or cancelled
answer, a pairing code, or junk at the connect prompt asks again without spending
one of the 3 connection attempts; the connect prompt accepts a bare port,
`IP:port` and `localhost:port`; a number is treated as a pairing code only when it
has exactly 6 digits and is above 65535, so a 5-digit port is always accepted.

What `aift-mail-termux-android-unlock.sh` does:
1. Installs `android-tools` (adb) if it is missing.
2. If adb is not connected yet, tries to open Developer options / the Wireless
   debugging screen (`am start`), and prints the steps if that fails.
3. Finds the **pairing** port itself by polling `adb mdns services` for
   `_adb-tls-pairing._tcp` while you tap "Pair device with pairing code". Only if
   that fails does it ask for the port. The port prompt accepts a bare port, the
   `IP:port` pasted from the popup, or `IP:port code` on one line. If you type the
   6-digit code there, it says so ("that looks like the pairing code; the port is
   the number after the colon") and asks again instead of exiting.
4. Asks for **only the 6-digit pairing code**: in a pop-up
   (`termux-dialog text -n -t "ADB pairing code"`) when termux-api and the
   Termux:API app are installed, otherwise at the Termux prompt. Android does not
   let any app read the pairing code, so this one value has to be typed. The code
   is never printed or saved.
5. Runs `adb pair localhost:PORT CODE`. If localhost fails (for example a protocol
   fault), it tries the phone's Wi-Fi IPv4 (`ip -4 addr show wlan0`, or `ifconfig`,
   or the IP you pasted) with the same port and code in the same attempt. Up to 3
   attempts; **after every failed attempt it asks for a fresh port and code** and
   tells you to tap "Pair device with pairing code" again, because both change when
   the dialog is reopened. Port/code given by args or env are used only for the
   first attempt. Then it finds the **connect** port (`_adb-tls-connect._tcp`) and
   runs `adb connect` (localhost, then Wi-Fi IP); if needed it asks for the
   main-screen port, accepting an `IP:port` paste. If adb is already connected,
   pairing is skipped. Messages say only "via localhost" or "via the phone's
   Wi-Fi address"; IPv4 addresses in adb error lines are replaced with `<ip>`.
6. Applies `device_config set_sync_disabled_for_tests persistent` and
   `device_config put activity_manager max_phantom_processes 2147483647`; on
   Android 12L+ (sdk 32+) also `settings put global settings_enable_monitor_phantom_procs false`.
7. Reads `max_phantom_processes` back and prints `PHANTOM LIMIT: PASS` or `FAIL`.
8. Turns on `termux-wake-lock` and reminds you to set Termux battery to Unrestricted.
   Wireless debugging can be turned off afterwards.

Read-only check: `bash ops/mail/termux/aift-mail-termux-android-unlock.sh --status`.
Undo: `bash ops/mail/termux/aift-mail-termux-android-unlock.sh --undo`.
`aift-mail-termux-status.sh` and the preflight also print one `phantom limit:` line
(raised / the value / `unknown - run android-unlock`); they never start adb or pair.

Manual route, if you prefer:

- **Android 14 and later (no computer needed):** enable Developer options
  (Settings › About phone › tap *Build number* 7 times), then
  **Settings › System › Developer options › Apps › "Disable child process restrictions"**
  = on. The toggle turns itself off again if Developer options are disabled, so leave
  Developer options on. Some phone makers rename or move it; search settings for
  "child process".
- **Android 12 and 13 (needs a computer with `adb`, or wireless debugging):**
  ```bash
  adb shell "/system/bin/device_config set_sync_disabled_for_tests persistent"
  adb shell "/system/bin/device_config put activity_manager max_phantom_processes 2147483647"
  ```
  The first stops Google Play services from resetting the value; the second raises
  the limit from the default 32. On Android 12 these do not stop the separate
  "excessive CPU" killing. Check with
  `adb shell "/system/bin/dumpsys activity settings | grep max_phantom_processes"`.
- **Always:** run `termux-wake-lock` (the start script does this when available) and
  exclude Termux from battery optimisation. The wake lock helps against sleep, not
  against the phantom-process killer.

### How the loopback proof works, and its three honest caveats

- **Sender is `no-reply@localhost` in loopback mode.** Mox's local test mode
  exempts only the domain `localhost` from its DNS check of the sender domain
  (Mox otherwise answers `451`/`550` to its own loopback delivery). The relay
  accepts a `localhost` sender only when `MAIL_ALLOW_LOCALHOST_SENDER=1`, which
  only the loopback start path sets; recipients are never relaxed. Everything else
  (signature, replay, link allowlist, caps, kill switch, Mox webapi, queue, webhooks)
  is the production code. The production sender `no-reply@mail.aifreedomtrust.com`
  is exercised only on a real host.
- **Mox still needs a DNS answer, not mail traffic.** Mox's SMTP server looks up the
  sender domain even for `localhost`. Plain Termux has no `/etc/resolv.conf`, which a
  static Go binary needs, so `start` runs Mox under `proot` with Termux's
  `resolv.conf` bound in (`pkg install proot` is part of the installer; opt out with
  `AIFT_MOX_NO_PROOT=1`). The phone therefore needs **any working Wi-Fi or data
  connection for DNS**; in airplane mode loopback delivery fails with `451` and the
  relay unit tests are what you can run. UNVERIFIED on a real device.
- **Mox logs envelope addresses at info level** (it is an MTA). The relay's own log
  and state never contain the recipient, and no log or state file ever contains a
  link or token (the loopback test checks both). The `localserve` banner in
  `mox.log` prints Mox's stale default passwords; the start script replaces the
  account passwords with the secret files, so those banner values do not work.

### Live (outbound-only) mode: gated, probably never on a phone

`aift-mail-termux-start.sh live` refuses unless `preflight.json` is under 60
minutes old and says `CAN DELIVER DIRECTLY` (outbound 25 open, global non-CGNAT
public IP, forward-confirmed PTR equal to `AIFT_MAIL_HOSTNAME`). Even then it
creates the relay kill file first, so nothing sends until you run
`aift-mail-termux-killswitch.sh off`, and it still needs DNS (A2), warm-up and the
founder's go (sections 4, 7, 8). It needs your own `live/config/domains.conf` and
`live/tls/local.{crt,key}`. The live template is **UNTESTED**; treat it as a
starting point, not a supported path.

### Security notes for the phone

- Secrets are files (0600). The relay reads them from file paths (not from the
  environment), account passwords are set from stdin, and the scripts print only the
  fact that a file was made. The two webhook tokens are also written into Mox's
  generated config files, which are 0600 in a 0700 directory.
- All listeners are `127.0.0.1`. Other apps on the phone can still reach loopback;
  that is why the relay requires HMAC and Mox requires basic auth.
- Mox's queue holds message bodies until delivery; Android app storage is private to
  Termux unless `termux-setup-storage` is used (do not point `AIFT_MAIL_HOME` at shared storage).

## 11. Moving to a mail-capable host later (the layer stays portable)

Nothing in the relay is phone-specific. The phone and the host differ only in the
wrapper around the same two programs:

| Piece | Phone (Termux) | Mail-capable host (sections 2-9) |
|---|---|---|
| Relay | `node ops/mail/relay/src/main.mjs` via `aift-mail-termux-start.sh` | same code, in the `relay` container |
| Mox | `mox localserve` (loopback) or `mox serve` on high ports | `mox serve` with `ops/mail/mox/*.template`, ports 25/443 |
| Secret files | `secrets/relay-hmac-secret`, `relay-hash-key`, `mox-webhook-token`, `mox-webapi-password` | identical names via `aift-mail-secrets-init.sh` |
| Sender | `no-reply@localhost` (loopback) | `Booksmith AI <no-reply@mail.aifreedomtrust.com>` |
| Kill switch | `KILL` file in `relay-state/` | same file, `aift-mail-killswitch.sh` |
| Tests | `loopback-test.sh`, `npm run test:mail` | `npm run test:mail`, section 7 |

Move checklist (each A-class step needs its own go):

1. **Choose a host** (A3): static IPv4, outbound 25 open or unblockable, settable PTR (section 2). Run `aift-mail-termux-preflight.sh` equivalent there: `node ops/mail/termux/preflight.mjs` works on any host with Node 22 and must say `CAN DELIVER DIRECTLY`.
2. **Do not copy the phone's secrets.** Create fresh ones with `aift-mail-secrets-init.sh` (they are cheap). `relay-hmac-secret` is the only value the gateway Worker also holds (A2).
3. Follow sections 3-8 unchanged. Generate DKIM keys on the new host. Phone loopback keys are throwaway and were never published.
4. Keep the relay's `relay-state/` only if you want the caps and suppression list; it can be lost safely.
5. Retire the phone side: `aift-mail-termux-stop.sh`, then delete `~/.aift-sacramento-node-001/mail` (the secrets and Mox queue).
6. The phone stays useful as the offline regression rig: `loopback-test.sh` is how you re-prove the path after any relay change.

If you later want the gateway Worker to reach a phone-hosted relay (not recommended), it
needs a tunnel (A2) and the same HMAC; inbound mail would still be impossible.


## 12. Verify everything and sync the repos (one script, Termux or any Linux box)

`scripts/aift-verify-and-sync.sh` checks the whole Federation mail build and brings the local repos up to date. It sends **no mail**
and changes nothing on GitHub unless you run it with `--merge` and type the full word `MERGE`.

Paste in Termux (downloads the script to a file, shows its SHA-256, then runs it in dry-run mode):

```bash
curl -fsSL https://raw.githubusercontent.com/AIFreedomTrustFederation/VPS/feat/federation-mail-relay/scripts/aift-verify-and-sync.sh -o ~/aift-verify-and-sync.sh && sha256sum ~/aift-verify-and-sync.sh && bash ~/aift-verify-and-sync.sh
```

| Step | What it does |
|---|---|
| Sync | Clones `VPS` and `www.aifreedomtrust.com` into `~/aift-repos` if missing, `git fetch --all --prune`, fast-forwards local `main`, and creates or fast-forwards a local tracking branch for every open same-repo PR (`gh pr list` if `gh` is logged in, else the public GitHub API, else all remote branches). Uncommitted work stops that repo's sync (or `--stash` stashes it). A local branch that is ahead or diverged is reported and left alone. |
| Verify | In throw-away sparse worktrees (your checkout is untouched) runs, on `main`, each merge candidate and FIAM-02: Termux tests, mail-compose tests, preflight tests, relay tests, mail-worker tests, this script's own tests, the gateway tests, and the gateway to relay e2e. `--all-prs` runs them on every PR branch. |
| Live (read only) | DNS over HTTPS (Cloudflare, and a second resolver for the MX): MX x3, one SPF, DKIM `cf2024-1`, DMARC `p=none` on the apex and on `mail.`, the `cf-bounce.mail` MX/SPF/DKIM; the Worker's `/healthz`; and one **unsigned, empty** POST to `/v1/send`, which must be rejected (`503 relay_disabled` while the kill switch is on, `401 signature_missing` once unlocked). The expected state is read from `MAIL_RELAY_DISABLED` in `cloudflare/mail-worker/wrangler.jsonc` on the mail branch (override: `--expect-locked` / `--expect-unlocked`), so drift between the repo and the deployed Worker is a FAIL. |
| Merge | Only with `--merge`, only if every check passed, never with `--skip-live` or `--skip-sync`. The merge of the candidates (default: the VPS mail branch and the www email-verification branch; override with `AIFT_VPS_MERGE` / `AIFT_WWW_MERGE`) is rehearsed in a worktree and the suites run on the merged result. Then it prints the plan, warns that pushing `main` starts deploy workflows (the www repo deploys the gateway), and requires you to type `MERGE`. A conflict aborts that merge and refuses the run. It fast-forwards local `main` and runs a plain `git push origin main` (never forced; branch protection may reject it and the script says so). |

Flags: `--dry-run` (default), `--merge`, `--skip-live`, `--skip-sync`, `--all-prs`, `--stash`, `--expect-locked`, `--expect-unlocked`, `--yes` (accepts Termux package installs only), `--help`.
Missing Termux packages (git, nodejs, python, curl; optional gh) are installed only after a y/N prompt. Node 22.13+ with `node:sqlite` is required for the mail-worker tests and the e2e; without it they FAIL rather than silently skip.

The log is `~/.aift-sacramento-node-001/mail/verify-<timestamp>.log` (0600). Everything shown or logged passes through a sanitizer that removes
IPv4/IPv6 addresses, serial/ICCID/IMEI/android_id/adb identifiers, long digit runs, tokens and URL credentials. Tests: `python3 tests/test-verify-and-sync.py` (offline: local bare repos and a local mock of GitHub, DoH and the Worker).


### Federation sender cutover (candidate, not deployed)

Coordinate gateway `EMAIL_FROM` and relay `MAIL_FROM` / Termux `AIFT_MAIL_FROM` to `AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>` in the same authorized commissioning window. Keep the existing authenticated address, sender binding, link allowlist, HMAC, quotas, replay checks and kill-switch state. Earlier evidence tables describe their historical sender. If a mismatch occurs, pause sends and restore the previously working paired configuration. Do not change the public identity-link origin until the root-domain identity flow handles token fragments and real external verification/reset tests pass. No arbitrary sender override is authorized by this change.
