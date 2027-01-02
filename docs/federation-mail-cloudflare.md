# Federation mail on GitHub + Cloudflare free plan (design)

Status (2026-12-08 22:41 PST): **deployed, sending UNLOCKED** (founder, 22:40 PST: "I want sending to be unlocked and fully functional").
Email Routing is enabled, `mail.aifreedomtrust.com` is onboarded for Email Sending, DMARC is `p=none`, and the
`aift-mail` Worker accepts signed requests. One destination address (the founder's) is registered and shows as
verified. There are no routing rules yet. The actual state, every change and its rollback are in section 12, and the sign-up
integration is in section 13. Sections 0-11 are the original design, kept for the record.
Prepared 2026-12-08 (PST) for ledger issue `AIFreedomTrustFederation/www.aifreedomtrust.com#82`
(FIAM-INFRA-01/02). Code: `cloudflare/mail-worker/` (tested, dry-run builds, not deployed).

Constraints: no paid services; V45 rules (no fabrication, no secrets / personal data / home IP /
device identifiers in the repo); push to `feat/federation-mail-relay`, no new PR.

Legend: **[doc]** = read from the cited Cloudflare page on 2026-12-08. **[api]** = read-only
call to the Cloudflare API the same evening. **[unconfirmed]** = not verified, do not rely on it.

## 0. Summary

1. **Inbound is fully free and fits.** Email Routing is free and unlimited on the Free plan
   [doc 1]; an Email Worker can store metadata and forward to a verified address.
2. **Outbound on the free plan reaches only verified destination addresses.** Sending to any
   other recipient needs Workers Paid [doc 1, 2]. So the honest v1 is: Federation-internal and
   opted-in (verified) recipients only. **Public sign-up mail to arbitrary users is not
   possible at $0 on Cloudflare.** Section 3 states exactly what that means.
3. **Today the domain has no mail DNS at all** (no MX, SPF, DKIM or DMARC) [api, DoH]. Email
   Routing is `unconfigured` and disabled [api]. Nothing is in the way; nothing is protecting
   the domain from spoofing either.
4. Everything that changes DNS, enables Email Routing or creates an account-level resource is
   an **A3** approval; the scoped API token and GitHub secrets are **A2** (section 6).
5. The phone becomes a dev/backup node (section 8).

## 1. Target architecture

```text
GitHub (public repo AIFreedomTrustFederation/VPS)
  cloudflare/mail-worker/  ──PR/push──►  Actions: tests (no secrets)
                                          │ main + CF_MAIL_DEPLOY=enabled + environment approval
                                          ▼
                                   wrangler d1 migrations apply / wrangler deploy
                                          ▼
Cloudflare (free plan)
  Gateway Worker (aift-mcp-gateway)
     │ HMAC-signed POST /v1/send   (workers.dev URL, or a service binding: see 1.3)
     ▼
  Worker aift-mail ── D1 (replay, caps, suppression, kill switch, inbound metadata)
     │ fetch  : the ported relay policy ─► env.EMAIL.send()  (Email Sending, plain text)
     │ email  : Email Routing ─► allow-listed address ─► forward to a verified destination
     │ cron   : daily prune
  DNS (aifreedomtrust.com, Cloudflare): Email Routing records (apex) + Email Sending records (mail.)
```

### 1.1 Source and CI/CD (GitHub)

- Code lives in `cloudflare/mail-worker/`; tests run in `.github/workflows/cloudflare-mail-worker.yml`
  and in `npm run test:mail` (so `npm run qa:local`). The repo is public, and standard GitHub-hosted
  runners are free for public repositories [doc 12].
- The **deploy job is off by default.** It runs only on `main`, only when the repository variable
  `CF_MAIL_DEPLOY=enabled`, and only after a required reviewer approves the `cloudflare-mail`
  environment. It applies D1 migrations, then `wrangler deploy`, using the official
  `cloudflare/wrangler-action` pinned to a commit SHA [doc 11]. Secrets: `CLOUDFLARE_API_TOKEN` and
  `CLOUDFLARE_ACCOUNT_ID` as GitHub Actions secrets, as the Cloudflare guide prescribes [doc 11].
- Worker secrets (`MAIL_RELAY_HMAC_SECRET`, `MAIL_RELAY_HASH_KEY`, `MAIL_FORWARD_TO`) are set by the
  founder with `wrangler secret put` (or the dashboard), **never** through GitHub and never in the repo.
- Creating a Worker that does not exist yet needs product-level `Admin`; deploying an existing one
  needs only `Editor` for that Worker [doc 13]. So the first deploy is a founder-run step (or a
  temporary Admin token); the CI token afterwards can be limited to `Editor` on `aift-mail`.

### 1.2 Inbound: Email Routing → Email Worker

- Email Routing on the apex sends mail for allow-listed addresses to the Worker's `email()` handler
  [doc 3]. The handler (`src/inbound.mjs`) **does not parse MIME**: on the Free plan a handler that
  does too much can fail with `EXCEEDED_CPU` (10 ms CPU limit) [doc 2, 4]. It checks the recipient
  against `MAIL_INBOUND_ADDRESSES`, records **metadata only** in D1 (time, our address, sender
  *domain*, size, `Authentication-Results`, action: no sender address, subject or body), and calls
  `message.forward()` to one **verified** destination address. Unknown address → `setReject`.
- `forward()` only works for addresses verified in the account [doc 5].
- Storing bodies in D1 is not planned: a D1 row/BLOB is capped at 2 MB while inbound mail can be
  25 MiB [doc 2, 7]. Storing full messages would need R2, which is not usable on the account today and
  needs a dashboard checkout [17] (section 7, risk R3). v1 forwards instead of storing.

### 1.3 Outbound: signed Worker with the relay policy

`src/relay.mjs` keeps the Node relay's order of checks and status codes
(`ops/mail/relay/src/app.mjs`):

| Step | Behaviour | Test (cloudflare/mail-worker/test) |
|---|---|---|
| Kill switch | `MAIL_RELAY_DISABLED=1` var **or** D1 `control.disabled='1'` → `503` | relay.test |
| Size / type | JSON only, ≤ 16 KiB → `415` / `413` | relay.test |
| HMAC | `x-aift-signature: t=<s>,v1=HMAC-SHA256(secret, "<t>.<raw body>")`, window 300 s past / 60 s future, optional next secret for rotation → `401` | signature.test (checked against Node's HMAC) |
| Replay | one atomic `INSERT OR IGNORE` of `sha256(v1)` → `409` | store.test, relay.test |
| Policy | one recipient, one sender from the identity table (section 14; default = `MAIL_FROM` only), subject/text limits, **plain text only**, ≤ 2 links, every link under the configured base URL, no extra fields → `422` | policy-parity.test (byte-identical to the relay's `policy.mjs`; 16 cases give identical results) |
| Suppression | suppressed recipient → `202`, nothing sent | relay.test |
| Per-recipient caps | ≥ 60 s apart, 5/hour, 10/day → `429` | store.test, relay.test |
| Daily cap | warm-up schedule 10/30/100/300/steady; no start date = 10; future date = 0; one atomic `UPDATE … WHERE n < cap` → `429` | store.test, relay.test |
| Send | `env.EMAIL.send({from,to,subject,text})`; binding restricted to one sender with `allowed_sender_addresses` [doc 6] | relay.test |
| Provider answers | unverified recipient (`E_RECIPIENT_PLAN_RESTRICTED` / `E_RECIPIENT_NOT_ALLOWED`) → `202` + counter `recipient_refused`; provider daily/rate limit → `429`; suspended → `503`; other → `502` | relay.test |

Differences from the Node relay, on purpose: the replay nonce is claimed right after the signature
verifies (stricter, race-free); there is no Mox webhook (delivery events are visible in Email
Sending's activity log [doc 2]); `/healthz` is public so it returns only `ok` / `disabled`; the
unverified-recipient answer is `202` so the gateway's account flows stay enumeration-resistant,
and the founder reads the `recipient_refused` counter. Say so if the gateway should instead
surface an error: it is a one-line change.

Calling the Worker: the `workers.dev` URL needs no DNS record (account subdomain exists [api]).
Hardening option: a **service binding** from the gateway Worker, then `workers_dev:false`, so the
endpoint is not public. The gateway's sender code lives in the `www.aifreedomtrust.com` repo and was
not changed or re-read for this document: how it builds the URL is **[unconfirmed]**.

### 1.4 Privacy trade-off (changed from the Mox design)

The Mox design kept message bodies on a host we control ("Cloudflare never sees bodies",
runbook). On Cloudflare the one-time sign-in link passes through Cloudflare's Worker and Email
Sending. Mitigations kept: links are meant to be one-time and short-lived (that is the gateway's design; not re-read for this document), plain text only, recipients
stored only as keyed hashes, logs carry no address/link/subject (tested: `relay.test`, "never
contain…"). The founder should accept this trade-off explicitly (section 6, A3-6).

## 2. What the free plan allows (cited)

| Item | Free-plan value | Source |
|---|---|---|
| Email Routing (inbound) | Unlimited, free | [1] |
| Email Sending (outbound) | Free **to verified destination addresses only**; any other recipient needs Workers Paid (3,000/month included, then $0.35 per 1,000) | [1] |
| Verified sends vs quotas | Do not count toward the monthly quota or the daily sending limit, and keep working when the account reaches its daily quota. Whether other rate limits can throttle them is **not stated** in the pages read: **[unconfirmed]** | [1, 2] |
| `send_email` binding | Works from a Worker; "no restriction attribute" still limited by plan to verified destinations; `allowed_sender_addresses`, `allowed_destination_addresses`, `destination_address` restrict further | [6] |
| Email Sending status | **Beta** | [8] |
| Message limits | 50 recipients, subject 998 chars, 25 MiB total, 16 KB headers; inbound 25 MiB | [2] |
| Routing | 200 rules per domain; 200 destination addresses per account (shared by all domains); 30 domains per zone (routing + sending) | [2] |
| Sending needs a domain | Domain must be onboarded to Email Sending; `from` must use it | [2, 9] |
| Workers | 100,000 requests/day (account, resets 00:00 UTC; error 1027 when exceeded); 10 ms CPU per invocation; 50 subrequests/request; 128 MB; 5 cron triggers/account | [10] |
| Email Worker | Billed as Workers; heavy handlers may hit `EXCEEDED_CPU` on Free | [2] |
| D1 | 5 M rows read/day, 100 k rows written/day, 5 GB total, 500 MB per database, 10 databases, row/BLOB ≤ 2 MB, 50 queries per invocation (a `batch()` counts as one), Time Travel 7 days | [7] |
| Workers KV | 100 k reads/day, **1,000 writes/day**, 1 GB, 1 write/s per key; reads are eventually consistent | [14, 15] |
| R2 | 10 GB-month, 1 M Class A, 10 M Class B per month, egress free; **needs an R2 subscription checkout**, and bucket listing returns HTTP 403 on this account [api] (R2 not enabled, or token scope: **[unconfirmed]**) | [16, 17] |
| Durable Objects | Free plan: SQLite-backed only, 100 k requests/day, 5 GB storage | [18] |
| GitHub Actions | Standard runners free for public repos | [12] |

Unit economics I estimated (not measured): one accepted send writes about 8-10 D1 rows
(nonce, send, daily, counter, each with its index), so the 100 k rows/day write limit allows
roughly 10 k sends/day; the real ceiling is the verified-recipient rule, not D1.

**Why D1 and not KV for state:** replay protection and the daily budget must be atomic. KV is
eventually consistent and allows 1,000 writes/day [14, 15]; D1 gives single-statement atomic
`INSERT OR IGNORE` / conditional upserts (SQLite semantics; tested on real SQLite, **not**
load-tested on D1 itself: **[unconfirmed]** under concurrent edge invocations).

## 3. Honest v1 scope (what follows from "no paid services")

**In scope for v1 (works at $0):**
- Inbound mail for allow-listed Federation addresses, forwarded to a verified mailbox, with a
  metadata log.
- Outbound one-time-link and notification mail **to verified destination addresses**: the founder,
  Federation operators and any member who has clicked Cloudflare's verification email (up to 200
  addresses per account).
- Policy parity with the Node relay, kill switch, caps, replay protection, CI deploy.

**Out of scope for v1 (needs a paid plan or another provider):**
- Mail to arbitrary public users (for example Booksmith sign-ups from people who are not verified
  destinations). Workers Paid is required [1]; it is a $5/month minimum subscription [26]. That is a
  founder decision outside this "no paid services" plan. Another free-tier mail provider might exist
  but was **not evaluated** here.
- Storing full inbound messages (needs R2, or paid D1 size classes: not needed for v1).
- Marketing or bulk mail: Email Service is transactional only [19].
- Bounce handling for non-verified recipients (none are sent).

Decision for the founder: either accept "verified recipients only" as the v1 product rule (the
gateway then must offer sign-in only to verified addresses, or say clearly that mail is not
available), or approve Workers Paid later as a separate A3 spend.

## 4. Current mail DNS snapshot (read-only, 2026-12-08 ~20:56 PST)

Zone `aifreedomtrust.com` (`04ad412885cc161452cc1110e0c7d400`), plan "Free Website", full setup,
active; Cloudflare name servers [api].

All DNS records in the zone [api: `GET /zones/{id}/dns_records`]:

| Type | Name | Content | Proxied |
|---|---|---|---|
| CNAME | `aifreedomtrust.com` | `aifreedomtrust.pages.dev` | yes |
| CNAME | `www.aifreedomtrust.com` | `aifreedomtrust.pages.dev` | yes |
| CNAME | `ssh.aifreedomtrust.com` | `<tunnel-id>.cfargotunnel.com` | yes |
| AAAA | `booksmith.aifreedomtrust.com` | `100::` | yes |

| Mail item | Current state | How verified |
|---|---|---|
| MX (apex) | **none** | zone records [api]; DoH query returned no answer |
| SPF (TXT, apex) | **none** | zone records [api]; DoH |
| DKIM | **none** (`cf2024-1._domainkey` absent) | DoH |
| DMARC (`_dmarc`) | **none** | DoH |
| `mail.` subdomain, `cf-bounce.` MX, `_mta-sts` | none | DoH |
| Email Routing | settings exist, `enabled:false`, `status:"unconfigured"`, no destination addresses; only rule is the default catch-all = **drop, disabled** | [api] `GET /email/routing`, `/rules`, `/addresses` |
| Email Sending | no sending subdomains; account `recipient_mode: "verified_only"`; sending reputation `healthy` | [api] `GET /email/sending/subdomains`, `/limits`, `/reputation` |
| DMARC reports feature | `enabled:false`, `status:"missing-dmarc-report"` | [api] |
| SPF inspect | **[unconfirmed]**: the connector's token got `403 forbidden` | [api] |

Notes: (a) Email Routing settings show `created` 2026-12-08 14:54 PST, before this task. (b) The
read of the DMARC-reports endpoint returned a record created at the moment of the read (20:56 PST),
so that GET appears to have initialised a disabled default; no DNS record or setting was
enabled. (c) The existing Workers are `aift-federation-verifier` and `aift-mcp-gateway`; D1 has one
database (`aift-verification-receipts`); KV none; R2 not enabled [api].

What Cloudflare says it **would** add if Email Routing is enabled now (`GET /email/routing/dns`,
a preview; priorities are assigned by Cloudflare at enable time and may differ):

```text
MX   aifreedomtrust.com  route1.mx.cloudflare.net.  (priority observed 90)
MX   aifreedomtrust.com  route2.mx.cloudflare.net.  (priority observed 56)
MX   aifreedomtrust.com  route3.mx.cloudflare.net.  (priority observed 82)
TXT  aifreedomtrust.com  "v=spf1 include:_spf.mx.cloudflare.net ~all"
TXT  cf2024-1._domainkey.aifreedomtrust.com
     "v=DKIM1; h=sha256; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAiweykoi+o48IOGuP7GR3X0MOExCUDY/BCRHoWBnh3rChl7WhdyCxW3jgq1daEjPPqoi7sJvdg5hEQVsgVRQP4DcnQDVjGMbASQtrY4WmB1VebF+RPJB2ECPsEDTpeiI5ZyUAwJaVX7r6bznU67g7LvFq35yIo4sdlmtZGV+i0H4cpYH9+3JJ78km4KXwaf9xUJCWF6nxeD+qG6Fyruw1Qlbds2r85U9dkNDVAS3gioCvELryh1TxKGiVTkg4wqHTyHfWsp7KD3WQHYJn0RyfJJu6YEmL77zonn7p2SRMvTMP3ZEXibnC9gz3nnhR6wcYL8Q7zXypKTMD58bTixDSJwIDAQAB"
```

## 5. DNS and setting changes, with rollback (all A3, none made)

Order matters: destination address → Worker deployed → routing records → rule → sending domain.

| # | Change | Exact result | Rollback |
|---|---|---|---|
| D0 | Verify the founder's destination address (Email Routing → Destination addresses); Cloudflare mails a verification link. Address is **not** recorded in the repo. | 1 verified destination address in the account | Delete the destination address (this also disables any rule using it) [5] |
| D1 | Enable Email Routing on the apex ("Onboard domain", or API `POST /zones/{id}/email/routing/dns`) | Adds the 3 MX, SPF TXT and DKIM TXT in section 4. Records are locked (managed) | **Disable Email Routing** (Settings): removes every routing MX/SPF/DKIM record Email Service added and stops inbound [9]. State returns to today's. If MTA-STS were ever enforced, relax it first [9] (none is set today: no `_mta-sts` name exists in the zone records) |
| D2 | Routing rule(s): `hello@` etc. → action "Send to a Worker" `aift-mail`; keep catch-all as drop/disabled | Mail to listed addresses reaches the Worker; anything else: "Address does not exist" | Delete the rule(s). **Note:** a deleted rule's address falls through to the catch-all if enabled, else is rejected [25] |
| D3 | Email Sending: onboard `mail.aifreedomtrust.com` | Adds `MX` ×3 on `cf-bounce.mail.…`, SPF TXT on `cf-bounce.mail.…`, DKIM TXT on `cf-bounce._domainkey.mail.…`, and `_dmarc.mail…` = `v=DMARC1; p=reject;` **only if no DMARC exists** [9, 20]. Exact values are generated at onboarding **[unconfirmed until then]** | "Remove domain" in Email Sending deletes the managed MX/SPF/DKIM; it leaves `_dmarc.mail` intact, so delete that TXT by hand if it was added [9] |
| D4 | Apex DMARC: `_dmarc.aifreedomtrust.com TXT "v=DMARC1; p=none; rua=mailto:<report address>"`, later `quarantine` then `reject` after clean reports. Cloudflare's DMARC reports feature (currently disabled, `missing-dmarc-report`) can supply the `rua` value | Monitoring policy; the report address is chosen at A3 and not recorded here | Delete the TXT. `p=none` has no delivery effect |
| D5 | (optional, later) MTA-STS | Not planned for v1 | n/a |
| D6 | Set the `MAIL_WARMUP_START` var (a date) at first real send | Raises the daily cap per the schedule | Clear the var (cap returns to 10/day) or set the D1 kill switch |

Existing records to merge: there is **no** existing SPF or MX, so there is nothing to merge. If an
SPF record is ever added by hand, keep exactly one `v=spf1` and merge includes [9].

**Apex CNAME caveat (resolved 2026-12-08: Email Routing enabled beside the proxied Pages CNAME; apex, www and booksmith still answer 200/301/200):** the apex is a proxied CNAME to Pages (flattened). Cloudflare
refuses a CNAME alongside A/AAAA/CNAME of the same name [21], and its docs do not say MX/TXT at the
apex are refused, but the DMARC-reports API lists the apex CNAME under `cname_spf_records`, which
suggests it is treated as an SPF-location conflict. Treat "enabling Email Routing on the apex works
beside the Pages CNAME" as **unproven until D1 is tried**. Fallback that needs no apex change: enable
Email Routing on the subdomain `mail.aifreedomtrust.com` only (subdomains are supported; catch-all
is apex-only) [22], and publish addresses like `hello@mail.aifreedomtrust.com`. Rollback is the same
(disable routing on the subdomain).

The gateway's sender stays `no-reply@mail.aifreedomtrust.com`, which matches the DNS in D3.
DKIM/SPF alignment of Email Sending's `cf-bounce` records with the `From` domain for DMARC is
**[unconfirmed]**: check the `Authentication-Results` of the first test mail (acceptance test AT-9)
before moving D4 beyond `p=none`.

## 6. Approvals the founder must give

**A1 (done by this change, no approval needed):** this document, `cloudflare/mail-worker/`, the
CI workflow (deploy off), tests. Read-only Cloudflare API calls.

**A2: credentials and deploy path (no public mail effect):**

| ID | Approval | Detail |
|---|---|---|
| A2-1 | Scoped Cloudflare API token for CI | Account-scoped to this account only. Permissions per the token builder [23]: Workers Scripts Edit, D1 Edit. Not DNS, not Email Routing, not zone-wide. First deploy needs product-level Admin (founder-run) [13] |
| A2-2 | GitHub Actions secrets and environment | Secrets `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`; environment `cloudflare-mail` with a required reviewer; repository variable `CF_MAIL_DEPLOY=enabled` only after A2-1 |
| A2-3 | Create D1 database `aift-mail` and put its id into `wrangler.jsonc` | Free: 10 databases, one used today [7] |
| A2-4 | Worker secrets | Founder generates two random ≥ 32-char secrets locally; `MAIL_RELAY_HMAC_SECRET` is set on **both** `aift-mail` and the gateway Worker; `MAIL_RELAY_HASH_KEY` on `aift-mail`; `MAIL_FORWARD_TO` = the verified address. Values never enter chat, the repo or GitHub |
| A2-5 | First deploy of `aift-mail` with `MAIL_RELAY_DISABLED=1` | Worker exists, answers `503`, sends nothing |

**A3: production effect, spend or irreversible (each separately approved):**

| ID | Approval |
|---|---|
| A3-1 | Enable Email Routing (D1, or the subdomain fallback) and add the MX / SPF / DKIM records |
| A3-2 | Verify destination address(es) (D0) and create routing rules (D2) |
| A3-3 | Onboard `mail.aifreedomtrust.com` for Email Sending (D3) |
| A3-4 | Publish the apex DMARC record (D4) and choose its report address |
| A3-5 | Point the gateway at `aift-mail` and clear the kill switch (go-live) |
| A3-6 | Accept the privacy trade-off in 1.4 and the "verified recipients only" product rule in section 3 |
| A3-7 | **Anything paid:** Workers Paid ($5/month minimum, to mail unverified recipients), enabling R2 (checkout), or any other subscription. **Not requested here.** |

## 7. Risks and open items

| ID | Risk / unknown | Handling |
|---|---|---|
| R1 | Email Sending is **Beta** [8]; behaviour and limits may change | Re-read the pricing and limits pages before A3-3 and at go-live |
| R2 | Apex CNAME vs apex MX/SPF (section 5) | Try D1 on a quiet window; fallback to the `mail.` subdomain |
| R3 | R2 is not usable today: bucket listing returned HTTP 403 (not enabled, or token scope; the docs say an R2 subscription checkout is needed [17]). Whether checkout needs a payment method is **[unconfirmed]** | v1 does not use R2 |
| R4 | The 100 k requests/day Workers limit is account-wide and shared with the other Workers [10]; a flood of bad requests could exhaust it and take mail (and the gateway) down for the day | HMAC rejects early (cheap); consider a fail-closed route and WAF rate limits later; monitor usage |
| R5 | Free 10 ms CPU: HMAC + policy + D1 calls run in the Worker; CPU for a full send was **not measured on Cloudflare** | Measure after A2-5 with a signed test request; D1 waits do not count as CPU [10] |
| R6 | D1 atomicity under concurrency: relies on SQLite semantics, tested on SQLite only | Load-test with parallel signed requests in acceptance test AT-6 |
| R7 | Verified-recipient rule makes public sign-in mail impossible | Section 3 decision |
| R8 | Cloudflare sees message bodies (one-time links) | Section 1.4; keep links short-lived (gateway side, not verified here) |
| R9 | Deleting a destination address silently disables rules that use it [5] | Monitor via acceptance test AT-8 |

## 8. The phone: dev/backup

- `ops/mail/` (Mox + relay) and `ops/mail/termux/` stay in the repo as the **offline dev/test and
  disaster-recovery** path: the 14-check loopback proof still runs on the phone (and on any box) with
  no mail leaving it. The phone's preflight verdict stays **DEV/TEST NODE ONLY** (port 25 blocked,
  ISP-controlled PTR, Xfinity (Comcast) residential line).
- The Node relay remains the **reference implementation** of the policy; the Worker's parity test pins
  `policy.mjs` byte-for-byte to it.
- Production secrets are **not** shared with the phone. The phone uses its own throw-away loopback
  secrets (as today).
- Retire nothing now. Once the Worker is live and AT-1…AT-12 pass, mark the Mox host plan
  (runbook sections 2-9) "not pursued unless public-recipient mail is needed" in the ledger.

## 9. Acceptance tests

Pre-deploy (A1, all automated; pass today):

| ID | Test | Result 2026-12-08 |
|---|---|---|
| AT-0a | `npm --prefix cloudflare/mail-worker test` | 52/52 pass |
| AT-0b | `npm run test:mail` and `npm run qa:local` | green (see checkpoint) |
| AT-0c | `wrangler deploy --dry-run` builds (no deploy) | OK, 22.6 KiB / 6.9 KiB gzip |
| AT-0d | `actionlint` on the workflow | clean |

Post-deploy (run in order; each needs the A2/A3 step in brackets):

| ID | Test | Pass condition |
|---|---|---|
| AT-1 [A2-5] | `GET /healthz` with `MAIL_RELAY_DISABLED=1` | `200 {"status":"disabled"}`; signed good request → `503` |
| AT-2 | Unsigned / wrong-secret / stale-timestamp request | `401`; counters `rejected_signature` rise; nothing sent |
| AT-3 | Same signed request twice (after clearing the kill switch) | first `202`, second `409` |
| AT-4 | Off-allowlist link, HTML text, extra field, wrong sender | `422` each, nothing sent |
| AT-5 [A3-5] | Signed request to the **verified** founder address | `202`; mail arrives; plain text only; one link |
| AT-6 | 20 parallel signed requests with a daily cap of 10 | exactly 10 `202`, rest `429 daily_cap`; D1 `daily.n` = 10 |
| AT-7 | Signed request to an **unverified** address | `202`; no delivery; counter `recipient_refused` +1 (proves the free-plan rule) |
| AT-8 [A3-1/2] | Mail to a listed address; to an unlisted address | listed → forwarded to the verified mailbox, `inbound` row `forwarded`; unlisted (catch-all disabled) → rejected at SMTP [25]; if the rule routes to the Worker, an address missing from `MAIL_INBOUND_ADDRESSES` is rejected by the Worker |
| AT-9 [A3-3] | Headers of the AT-5 mail | `Authentication-Results` shows SPF / DKIM / DMARC pass for `mail.aifreedomtrust.com` (gate for moving DMARC past `none`) |
| AT-10 | Kill switch: insert D1 `control.disabled='1'` | `503` within one request; delete the row → `202` |
| AT-11 | DNS: DoH queries for MX, SPF, DKIM, DMARC, `cf-bounce.mail` | match section 5 exactly; one SPF record only |
| AT-12 | Logs and D1 after AT-2…AT-8 | no address, link, subject or secret present (grep the Worker logs and `SELECT` the tables) |
| AT-13 | Rollback drill (D3 → D1 order reversed) in a quiet window | DNS returns to section 4; web (`aifreedomtrust.com`, `www`, `booksmith`) unaffected |
| AT-14 | Usage check after a day | Workers requests, D1 rows read/written, Email Sending activity all inside section 2 limits |

## 10. Recommended next steps

1. Founder decides the product rule in section 3 (verified recipients only vs later Workers Paid).
2. Approve **A2-1…A2-5** (token, secrets, D1, first deploy with the kill switch on). This changes
   nothing public and proves CPU/limits on Cloudflare (R5, R6) with zero mail flowing.
3. Then approve **A3-1/A3-2** on a quiet window: verify the founder address, enable Email Routing
   (apex, or the `mail.` fallback if the CNAME conflict appears), add one routing rule, run AT-8.
4. Then A3-3 and AT-5…AT-9; only then A3-4 (`p=none`) and A3-5 (go-live).

## 11. Sources (all read 2026-12-08 PST)

1. https://developers.cloudflare.com/email-service/platform/pricing/
2. https://developers.cloudflare.com/email-service/platform/limits/
3. https://developers.cloudflare.com/email-service/get-started/route-emails/
4. https://developers.cloudflare.com/email-service/api/route-emails/email-handler/
5. https://developers.cloudflare.com/email-service/configuration/destination-addresses/
6. https://developers.cloudflare.com/email-service/configuration/send-bindings/
7. https://developers.cloudflare.com/d1/platform/limits/ and https://developers.cloudflare.com/d1/platform/pricing/
8. https://developers.cloudflare.com/email-service/ (overview: Email Sending is Beta)
9. https://developers.cloudflare.com/email-service/configuration/domains/
10. https://developers.cloudflare.com/workers/platform/limits/ and https://developers.cloudflare.com/workers/platform/pricing/
11. https://developers.cloudflare.com/workers/ci-cd/external-cicd/github-actions/
12. https://docs.github.com/en/billing/concepts/product-billing/github-actions (standard GitHub-hosted runners in public repositories stay free)
13. https://developers.cloudflare.com/workers/authorization/workers/
14. https://developers.cloudflare.com/kv/platform/limits/ and https://developers.cloudflare.com/kv/platform/pricing/
15. https://developers.cloudflare.com/kv/concepts/how-kv-works/
16. https://developers.cloudflare.com/r2/pricing/
17. https://developers.cloudflare.com/r2/get-started/
18. https://developers.cloudflare.com/durable-objects/platform/pricing/ and https://developers.cloudflare.com/durable-objects/platform/limits/
19. https://developers.cloudflare.com/email-service/reference/faq/
20. https://developers.cloudflare.com/email-service/configuration/subdomains/ (sending-subdomain records)
21. https://developers.cloudflare.com/dns/manage-dns-records/troubleshooting/records-with-same-name/
22. https://developers.cloudflare.com/email-service/configuration/subdomains/ (routing on a subdomain)
23. https://developers.cloudflare.com/fundamentals/api/reference/permissions/
24. Email Sending Workers API (binding, error codes): https://developers.cloudflare.com/email-service/api/send-emails/workers-api/
25. Routing rules, catch-all semantics: https://developers.cloudflare.com/email-service/configuration/email-routing-addresses/
26. Workers Paid minimum: https://developers.cloudflare.com/workers/platform/pricing/

Cloudflare API reads used (GET only): zone, DNS records, `email/routing`, `email/routing/dns`,
`email/routing/rules[/catch_all]`, `email/routing/addresses`, `email/auth/dmarc-reports`,
`email/auth/spf/inspect` (403), `email/sending/subdomains|limits|reputation`, account Workers,
D1, KV, R2 and Pages listings. No POST/PUT/PATCH/DELETE was sent.

## 12. Deployed state and rollback (2026-12-08, 21:11-21:16 PST)

Pre-change snapshot: taken at 21:11 PST through the Cloudflare connector. It is stored on the operator box
only, not in the repo, and its DNS records were identical to section 4. Every change below went through the
existing Cloudflare connector. No API token was created and no privilege was added. Nothing paid was enabled.

| # | Created / changed | Exact result | Rollback |
|---|---|---|---|
| C1 | D1 database `aift-mail` (`e44f5d5b-7d50-454d-817a-caa3f8ceadfa`) | Schema `0001_init.sql` applied; `d1_migrations` row `0001_init.sql` (so `wrangler d1 migrations apply` will not re-run it); `control.disabled='1'` | Delete the database (`DELETE /accounts/{id}/d1/database/{uuid}`). It holds only test counters, keyed hashes and nonces |
| C2 | Worker `aift-mail` (9 modules from `cloudflare/mail-worker/src` at this commit), bindings `DB`, `EMAIL` (`send_email`, sender `no-reply@mail.aifreedomtrust.com` only), vars as in `wrangler.jsonc` incl. **`MAIL_RELAY_DISABLED=1`**; cron `17 3 * * *`; `workers.dev` URL `https://aift-mail.aifreedomtrust.workers.dev` | Live; `/healthz` = `{"status":"disabled"}`; every send `503` | Delete the Worker (removes its secrets, cron and URL) |
| C3 | Worker secrets `MAIL_RELAY_HMAC_SECRET`, `MAIL_RELAY_HASH_KEY` (random 256-bit each, generated on the operator box, stored only in 0600 files outside any repo, never printed) | Present (names only verified) | Delete the Worker, or `DELETE …/secrets/{name}` |
| C4 | DNS TXT `_dmarc.aifreedomtrust.com` = `"v=DMARC1; p=none;"` | Resolves on 1.1.1.1 and 8.8.8.8 | Delete that TXT record |
| C5 | DNS TXT `_dmarc.mail.aifreedomtrust.com` = `"v=DMARC1; p=none;"`. It was published **before** sending onboarding so that Cloudflare did not add its default `p=reject` (founder: DMARC at `p=none`) | Resolves | Delete that TXT record (if the sending domain still exists, Cloudflare's "fix DNS" could add `p=reject`) |
| C6 | **Email Routing enabled** on the apex (status `ready`). Cloudflare added MX `route1/2/3.mx.cloudflare.net` (priorities 90/56/82, locked), TXT `"v=spf1 include:_spf.mx.cloudflare.net ~all"`, TXT `cf2024-1._domainkey` (DKIM, locked; value in section 4) | All resolve publicly; web hosts unaffected | `POST /zones/{zone}/email/routing/disable` (dashboard: Email Routing > Settings > Disable). This removes every routing MX/SPF/DKIM record it added [9] |
| C7 | **Email Sending domain** `mail.aifreedomtrust.com` (subdomain id `e8e1b80f69db488185c52ba38b4e4bb7`, return path `cf-bounce.mail.aifreedomtrust.com`, DKIM selector `cf-bounce`). Cloudflare added MX ×3 on `cf-bounce.mail…` (90/56/82), TXT SPF on `cf-bounce.mail…`, TXT DKIM on `cf-bounce._domainkey.mail…` (all locked) | All resolve publicly. The subdomain reports `preview_enabled: true` (meaning **[unconfirmed]**) | `DELETE /zones/{zone}/email/sending/subdomains/{id}` (dashboard: Email Sending > Settings > Remove Domain). This deletes the cf-bounce records and leaves `_dmarc.mail` [9] |

Not set, on purpose: `MAIL_FORWARD_TO` and `MAIL_INBOUND_ADDRESSES` (no inbound rule yet; the Worker rejects
inbound), destination addresses, routing rules, the catch-all (still drop/disabled), and gateway wiring.
Untouched: apex/`www` CNAMEs, `ssh`, `booksmith`, and the `aift-mcp-gateway` / `aift-federation-verifier` Workers.

Order to roll everything back: C7 → C6 → C5 → C4 → C2/C3 → C1.

### 12.1 Live acceptance results (2026-12-08 21:13-21:16 PST)

The kill switch was lifted for about three minutes so the rejections could be tested. During that window
there were **no verified destination addresses** in the account, so Cloudflare could not deliver anything.
Both switches were then restored: D1 first (tested alone), then the variable.

| Test | Result |
|---|---|
| AT-1 kill switch on (`MAIL_RELAY_DISABLED=1` + D1): `/healthz` and a signed request | `{"status":"disabled"}`, `503 relay_disabled` PASS |
| AT-2 no signature / wrong secret / stale (−600 s) / future (+300 s) | `401 signature_missing / signature_invalid / signature_stale / signature_future` PASS |
| AT-2 wrong content type / 20 KB body | `415` / `413` PASS |
| AT-4 off-allowlist link / HTML / extra field / wrong sender | `422 link_not_allowed / text_not_plain / unexpected_field / sender_not_allowed` PASS |
| AT-3 replay (a policy-invalid body that can never be sent, signed once, posted twice) | `422`, then `409 replay` PASS |
| AT-7 valid signed request to an **unverified** address (`example.com`, reserved) | `202`; D1 counter `recipient_refused`=1. Cloudflare refused the recipient under the free-plan rule and nothing was delivered. A second identical send gave `429 recipient_spacing` (per-recipient cap) PASS |
| AT-10 D1 kill switch alone (variable off) | `503 relay_disabled` PASS |
| AT-11 public DNS (1.1.1.1 and 8.8.8.8 DoH): apex MX ×3, SPF, `cf2024-1` DKIM, `_dmarc` ×2, `cf-bounce.mail` MX ×3 / SPF / DKIM | All match C4-C7; exactly one apex SPF PASS |
| Web hosts after the change | apex 200, `www` 301, `booksmith` 200 PASS |
| Final state | `/healthz` `disabled`, signed send `503` (both switches on) |

Not run (each needs a verified recipient or an inbound rule): AT-5, AT-6, AT-8, AT-9, AT-12 (logs), AT-13, AT-14.

### 12.2 To finish v1 (in order)

1. The founder is the first member and is verified **through the real sign-up flow** (section 13), not by
   adding his address by hand.
2. Then, if inbound is wanted: one routing rule (an address to Worker `aift-mail`), set `MAIL_INBOUND_ADDRESSES`
   and `MAIL_FORWARD_TO` (a verified address), and run AT-8.
3. A live send to the verified address (AT-5, AT-9 headers). Then clear the kill switch: delete D1
   `control.disabled` and redeploy with `MAIL_RELAY_DISABLED` removed or set to `"0"`.

### 12.3 Unlock (2026-12-08 22:41 PST)

Authorization: founder in chat, 22:40 PST: "I want sending to be unlocked and fully functional."

| # | Change | Rollback |
|---|---|---|
| U1 | D1 `aift-mail`: deleted the `control` row `disabled='1'` (table now empty) | `INSERT OR REPLACE INTO control (key, value) VALUES ('disabled', '1');` |
| U2 | Worker `aift-mail` redeployed from branch head `6f0e13fb` (includes the later policy security fixes `b226fa9d`, `422c7880`) with var `MAIL_RELAY_DISABLED="0"`. Bindings and secrets unchanged | Redeploy with `MAIL_RELAY_DISABLED="1"` (same upload path), and do U1's rollback |
| U3 | Destination address: the founder's address, registered at 22:41:50 PST. Cloudflare returned `verified` with the same timestamp as `created`, so it was verified at once (probably because it is the account's own email; **[unconfirmed]**) | Delete that destination address (Email Routing > Destination Addresses). This also disables rules that use it |

Unchanged: HMAC, replay protection, link allow-list, per-recipient caps, daily cap (10/day until `MAIL_WARMUP_START`
is set). The Worker has **no recipient allow-list**. Recipients are limited by Cloudflare's free-plan rule
(verified destination addresses only) and by the gateway's verified-destination gate (section 13). The only
allow-list binding is `allowed_sender_addresses` (the one fixed sender).

Live probes after the unlock (22:41 PST). No real person was addressed.

| Probe | Response |
|---|---|
| `/healthz` | `200 {"status":"ok"}` |
| P1 signed, policy-valid, fake unverified address on a domain we control (`unlock-probe-…@mail.aifreedomtrust.com`) | `202 {"status":"accepted"}`. D1 `recipient_refused` went 1 → 2, so Cloudflare's send API refused the recipient (free-plan verified-only rule). The relay answers `202` by design to avoid revealing recipient status. Inbound table still 0 rows |
| P2 unsigned | `401 signature_missing` |
| P3 wrong signature | `401 signature_invalid` |
| P4 same signed policy-invalid body twice | `422 link_not_allowed`, then `409 replay` |

Not done: no message to the founder's address (held until the parent says so), no gateway wiring, no merge, no token created.

## 13. Sign-up integration (built and tested, not deployed)

Where: `www.aifreedomtrust.com`, branch `fiam/fiam41-email-verification`. This is the existing branch that
holds the email sign-up flow and the `FetchEmailSender` HMAC webhook. No PR was opened.

Inventory (what exists, checked 2026-12-08):

| Assumed component | Finding |
|---|---|
| Sign-up / account flow | `AccountStore` Durable Object (`AccountsLogic`) in the `aift-mcp-gateway` Worker, served on `booksmith.aifreedomtrust.com`. Email sign-up, single-use links, resend/reset/email change: **only on `fiam/fiam41-email-verification`** (commit `f1328fe`), not on `main` and **not live**. The live gateway (deployed from `294c57ec`) has no email delivery |
| `id.` host | **Does not exist** (no DNS record, no Worker domain) |
| Gateway `FetchEmailSender` + `signWebhook` | Exists on that branch; byte-compatible with the relay (local e2e below) |
| Relay policy port | `cloudflare/mail-worker` (this repo), deployed (section 12) |
| IPv6 /64 limiter (276a9fec, PR #95) | Exists only on `feat/fiam-02-recovery-key`. Ported verbatim (`clientKey`) into the email branch for registration and per-IP email caps |
| Turnstile | Exists only on PR #95's branch, not live, not on the email branch. **Not added** (separate A2 item) |
| Gateway D1/KV bindings | **None.** The gateway uses Durable Objects (`ACCOUNTS`, `WORKSPACE`) and `AI` only. No new storage was added |
| Deploy pipeline | `federation-mcp-deploy.yml`: `main` only, protected environment, SHA health check. Branch pushes do not deploy |

Gaps filled (new code, each with its reason):
- `src/email-destinations.mjs`. No component talked to Cloudflare's destination-address API, which the free
  plan makes a delivery prerequisite. `VerifiedDestinationSender` wraps the existing sender, so sign-up,
  resend, reset and email change all go through the gate with no new endpoints.
- Destination removal on account deletion and on a confirmed email change. No such cleanup existed, and
  stale destinations would use up the account's 200-address limit.
- Copy (generic responses, UI, consent): members must know the first email may come from Cloudflare.

Flow: sign-up → existing caps (per address; per IPv4 or IPv6 /64) → account stored unverified → gate:
not a destination → `POST /accounts/{id}/email/routing/addresses` (Cloudflare emails its confirmation) and
nothing else is sent; the response is the same generic `pending_verification` for every case → member
confirms with Cloudflare → "Resend verification email" → gate sees `verified` → existing HMAC webhook →
`aift-mail` → Email Sending → the member opens the gateway's single-use link → verified. Cloudflare's
confirmation is never accepted as proof of account ownership.
Abuse: new destinations are refused at 25 pending or at 190 of 200; unconfirmed ones are pruned after 24 h.
Privacy: the gateway logs reason codes only and stores nothing new. Cloudflare holds the address while the
account exists.

Token (founder creates; never by an agent): **Account API token**, permission **Account > Email Routing
Addresses > Edit**, account resources limited to this account, no zone permissions; stored as the gateway
secret `CF_EMAIL_DESTINATIONS_TOKEN`. Dashboard: My Profile > API Tokens > Create Token > Create Custom
Token > Permissions: Account / Email Routing Addresses / Edit > Account Resources: Include / this account >
Create; paste it with `wrangler secret put CF_EMAIL_DESTINATIONS_TOKEN` (or the Worker's Settings >
Variables and Secrets).

Tests: gateway suite 100/100, including 12 new tests (mocked Cloudflare API: gate, paging, caps, prune,
removal, logs, fail-closed config, full sign-up journey, email change, /64 rotation). Cross-repo local e2e
`cloudflare/mail-worker/e2e/gateway-signup.e2e.mjs` runs the real gateway code over HTTP against the real
relay code: 11/11 PASS (sign-up, Cloudflare confirmation gate, kill switch 503, signed 202, plain text, link
under the allow-listed base, verify, sign-in, deletion removes the destination, no plaintext address in relay
state).

## 14. Per-program sender identities (V50 step 1; branch `feat/mail-sender-identities`, not deployed)

Status: **code and tests only.** Nothing here is deployed, no DNS or Cloudflare setting changed, and the new
variable is empty, so production behaviour is identical to section 12 until someone enables an identity.
Opens as one follow-up PR after #68 merges (founder's explicit exception to "no new PRs").

What changed
- `policy.mjs` (both copies, parity test) holds the **identity table**: `no-reply` "AI Freedom Trust
  Federation" (the default), `booksmith` "Booksmith AI", `hermes`, `mysterion` and `aetherion`
  ("<Name> (AI Freedom Trust Federation)"), all on `mail.aifreedomtrust.com`. The parenthesised form keeps the
  Federation name visible so a program cannot present itself as an independent sender.
- `validateMessage` accepts a payload `from` only if it is **byte-identical** to a canonical
  `Name <address>` string in the allowed set. No trimming, case folding, quote handling or address parsing of
  the payload value, so case, whitespace, quoting, display-name and look-alike-domain tricks all fail with
  `422 sender_not_allowed`. The default sender is always allowed; the other four only if both in the table
  and listed in `MAIL_SENDER_IDENTITIES` (default deny: empty). Unknown, duplicate or off-domain names in
  that variable are configuration errors (the Worker answers `500 misconfigured`, the Node relay will not start).
- The validated identity is what gets handed to Email Sending (Worker) or Mox webapi (Node relay); the
  relay no longer always sends as `MAIL_FROM`.
- `wrangler.jsonc`: `allowed_sender_addresses` lists the five addresses (binding-level defence in depth; the
  policy is the gate) and `MAIL_SENDER_IDENTITIES` is `""`. Compose passes `AIFT_MAIL_SENDER_IDENTITIES`.
- Tests: `cloudflare/mail-worker/test/sender-identities.test.mjs` (table; default deny; 28 spoof,
  look-alike, display-name, case, whitespace, Unicode, header-injection and non-string cases, run against both
  policy copies; configuration errors; end to end through the Worker relay) and
  `ops/mail/relay/test/sender-identities.test.mjs` (config; the From that reaches Mox).

What this does NOT do (honest limits)
- **It does not decide who may use an identity.** Every caller with the shared HMAC secret can use any
  *enabled* identity. V50 item 2 says a shared HMAC alone cannot authorize arbitrary From, so **do not enable
  an extra identity for a caller that is not the gateway** until per-sender keys / grants exist (plan step 2,
  Hermes owns the grant contract). Today only the gateway signs requests and it only sends the default.
- Link policy is unchanged: one `MAIL_PUBLIC_BASE_URL` for every identity (plan step 3).
- **Unverified: Cloudflare Email Sending accepting the four new local parts.** The domain is onboarded, so
  any local part should work, but it has not been probed. Before enabling, do one signed send per identity to
  the verified founder inbox and read SPF/DKIM/DMARC in the received headers.
- **Unverified: Mox.** The Node relay hands Mox the identity as From; Mox webapi only accepts From addresses
  that belong to the login account, so `domains.conf` needs those destinations (or aliases) on the `no-reply`
  account before the Mox path can enable an identity. Not exercised against a real Mox.
- Replies: none of the new addresses has an inbound route yet (`MAIL_INBOUND_ADDRESSES` is empty).

Enable / rollback (each is a production change; founder go required)
1. Deploy this branch (the Worker with the empty variable behaves as before).
2. Probe one identity, then set `MAIL_SENDER_IDENTITIES` to that name only and redeploy.
3. Rollback: set it back to `""` and redeploy, or use the existing kill switch (section 12). Roll the Worker
   back to the previous version if needed.


### Per-sender credential boundary (candidate; not commissioned)

The existing gateway HMAC keys authorize only the configured institutional sender. Enabling an additional identity requires a distinct HMAC secret for that identity: Worker secret `MAIL_SENDER_HMAC_BOOKSMITH`, `MAIL_SENDER_HMAC_HERMES`, `MAIL_SENDER_HMAC_MYSTERION` or `MAIL_SENDER_HMAC_AETHERION`; Node uses the matching `_FILE` variable (Compose maps the private mounted files `sender-<identity>-hmac`). Each secret is at least 32 characters and must be different from all configured default and other sender keys. Generate and provision privately using the existing authorized secret-management path; no values in GitHub. Leave MAIL_SENDER_IDENTITIES empty until provisioned, independently reviewed and authorized. Removal of a sender from the enabled list disables it. The exact body and timestamp remain signed; sender selection merely selects the credential to verify. This protects against cross-sender use of a single workload key; it does not yet establish per-recipient grant enforcement, individual human consent, key rotation without interruption for additional identities, or production delivery. Do not issue a key to an untrusted agent or expand allowed links. Prior shared-HMAC limitations in historical receipts are superseded only at this candidate's source level. Verify real delivery and Mox aliases separately.
