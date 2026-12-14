# AetherPost V1 — native node-to-node delivery vertical slice

Status: implemented and locally tested 2026-12-14 on branch `feat/aetherpost-vertical-slice` (base `e6771a66`, PR #77 merge). Not deployed. This document records what was actually built and verified, what is only locally tested, and what remains blocked. It does not claim hosted, independent, physical or production acceptance.

## 1. Reuse inventory (evidence-backed)

| Existing capability | Location | Reuse |
|---|---|---|
| Signed relay API, policy, replay cache, durable send counters, suppression, caps | VPS `ops/mail/relay/src/*` | Extended in place — no second relay, no new queue engine |
| Production gateway sender (`FetchEmailSender`, `signWebhook`) | `ops/mail/relay/test/fixtures/gateway/email.mjs` (byte-pinned) | Reused for every send in tests and the e2e |
| Termux loopback end-to-end (gateway→relay→Mox→mailbox) | `ops/mail/termux/loopback-e2e.mjs` | Precedent for real-process e2e; not reused (single-node SMTP path) |
| Kubo/libp2p two-peer lab | `ops/network` | Not used: this slice delivers over direct authenticated HTTP, no peer transport yet |
| Encrypted object storage, replication, repair | `ops/storage` | Not used: mailbox at-rest encryption deferred |
| Termux-001 key / FIAM / AIFT-OS controller | AIFT-OS | Not wired: per-node identity deferred |

Duplicates avoided: no second relay, no new queue/state machine, no new repository, no new authentication system, no new daemon.

## 2. Implemented modules

- `ops/mail/relay/src/mailbox.mjs` (new): durable mailbox. One atomic 0600 file per message, keyed by SHA-256 of the exact delivered body; 0700 directory; retention default 30 days (`MAIL_MAILBOX_RETENTION_DAYS`). `put` returns `duplicate` for an existing body; `list`/`get` serve the authenticated view; `prune` enforces retention.
- `ops/mail/relay/src/native-delivery.mjs` (new): signs the same envelope with the receiving node's secret (`t=<unix>,v1=<hex>` over the raw body), POSTs to `/v1/deliver`, retries 3 times (0/100/200 ms), and treats a receiver 409 `replay` as success (already persisted).
- `ops/mail/relay/src/app.mjs` (modified):
  - `POST /v1/deliver`: same signature verification (±300 s/60 s windows), same policy (`validateMessage`: single recipient, exact `MAIL_FROM`, 1–2 https links under the public base, plain text), replay cache, then durable mailbox write. Returns 202 `{status,id,delivery:'native'}`, 409 replay, 401 bad signature, 422 policy, 503 when no mailbox is configured.
  - `GET /v1/mailbox`: bearer `MAIL_MAILBOX_TOKEN_FILE` required (401 otherwise; 404 when no token is configured). Returns message metadata and text to the token holder only.
  - `GET /v1/mailbox/ui`, `/v1/mailbox/ui.js`, `/v1/mailbox/ui-main.js`: read-only viewer assets with strict CSP (`default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'`). The shell carries no message data; the API is the only path to bodies.
  - `/v1/send`: after the existing caps/suppression, a recipient whose domain matches `MAIL_NATIVE_ROUTES_FILE` is delivered natively and **never** falls back to Mox; failure after retries is 502 `upstream_unavailable` with a `handoff_failed` counter. Non-native recipients keep the existing Mox path unchanged.
  - `/healthz` reports `mailbox` and `nativeRoutes` counts (non-sensitive).
- `ops/mail/relay/src/config.mjs` (modified): `MAIL_NATIVE_ROUTES_FILE` (JSON array; https required unless loopback `MAIL_NATIVE_ALLOW_HTTP=1`; no credentials in URLs; secrets from 0600 files, ≥32 chars), `MAIL_MAILBOX_TOKEN_FILE`, `MAIL_MAILBOX_DIR` (default `/var/lib/aift-mailbox`, outside the relay state dir), retention days.
- `ops/mail/relay/src/main.mjs` (modified): creates the mailbox, prunes it on the existing 60-second sweep, logs mailbox/route counts at startup.
- `ops/mail/relay/ui/` (new): the authorized read-only viewer. `mailbox-ui.html` is a public shell with no message data and a strict CSP; `mailbox-ui.js` exports pure `renderMailbox`/`fetchMailbox` (every message field HTML-escaped — hostile `<img onerror>` is neutralized and the empty state is tested); `mailbox-ui-main.js` wires the token form and renders through the same module the tests exercise. Served at `/v1/mailbox/ui`, `/v1/mailbox/ui.js`, `/v1/mailbox/ui-main.js`.
- `ops/mail/relay/test/native-delivery.test.mjs` (new, 5 tests): two in-process relays (router A + mailbox B) covering delivery/display/no-Mox/state privacy, durable dedupe with a fresh signature, boundary refusals (401/422/401/404/503), persistence across an in-place restart with replay still rejected, and the viewer (shell carries no data, XSS escaping, empty state, authorized render).
- `ops/mail/relay/test/vertical-slice.e2e.test.mjs` (new, 1 test): two real `node src/main.mjs` processes on loopback with separate state/secret dirs, driven by the real gateway sender; SIGKILL interruption, restart persistence, replay rejection (exact and fresh signature), outage 502 with no Mox fallback, post-restart delivery, and display through the viewer shell plus authorized render.

Properties: replay protection is both the existing 10-minute signature nonce cache and durable body-hash dedupe (so a retry with a fresh signature cannot duplicate); the relay state files remain body-free (the canary and state-privacy tests still pass); mailbox bodies exist only in the 0700/0600 mailbox directory; the viewer shell contains no data and the render module escapes all fields.

## 3. Acceptance actually executed (local)

```
npm --prefix ops/mail/relay test        → 53/53 pass (47 pre-existing + 6 new), 4.4 s
npm run qa:local                        → exit 0 (root gate + workspace suites)
python3 tests/test-mail-compose.py      → 7/7 OK
python3 tests/test-mail-termux.py       → 57 tests OK (1 skipped)
```

New e2e assertions (real processes, loopback): real gateway sender → node A → native HTTP → node B mailbox; unauthenticated/wrong-token mailbox 401; relay state files contain no body/link; the viewer shell returns 200 with no message data and the same render module the browser runs shows the delivered message when the authenticated token is supplied; SIGTERM restart keeps the message and id; exact and fresh-signature replays return 409 without duplicating; node B killed → node A returns 502, `native_delivered` unchanged and no Mox `queued` counter; node B restarted → new message delivered once and the mailbox shows 3 messages. The focused viewer test also asserts XSS escaping (`<img src=x onerror=...>` neutralized), the empty state, and that the unauth API is 401.

## 4. Status distinctions (not conflated)

- **Implemented:** native delivery, durable mailbox, authenticated view, minimal read-only viewer application (token-authorized, no data in the shell), native routing with no SMTP fallback, retries and durable dedupe.
- **Locally tested:** 53/53 relay tests including the two-process e2e with viewer display; repo `qa:local`; mail compose/termux suites.
- **Hosted tested:** not achieved (no runner; PR #35 remains queued on the missing `aift-cortex-ci` runner — separate item).
- **Independently accepted:** not achieved (no ALO'ha/validator receipt for this slice).
- **Physically verified:** not achieved (two processes on one host, not two machines; this is not redundancy).
- **Production deployed:** not achieved (mail is not deployed; the production site is unchanged; deployment is the owner's act).

## 5. Blockers and exact next actions

1. **Node identity.** The HMAC secret identifies a credential, not a node. There are no per-node signing keys, node certificates, revocation, or signed service advertisements. Next: per-node Ed25519 identities and signed envelopes, revocation through the AIFT-OS controller, and wiring Termux-001/FIAM enrollment; keep the HMAC path only as a compatibility mode.
2. **Transport.** Delivery is direct authenticated HTTP with a static route table. Next: integrate `ops/network` Kubo/libp2p (or a relay-assisted transport) for NAT-traversed peers, carrying the same signature/policy/replay envelope, with peer authorization and revocation.
3. **At-rest encryption and replication.** The mailbox is plaintext 0600. Next: reuse `ops/storage` per-node sealed DEKs and replication/repair; encrypt the mailbox at rest and add recovery after an offline node.
4. **Application integration.** The slice includes a minimal read-only viewer (`/v1/mailbox/ui`) authorized by the mailbox bearer token, demonstrated by tests and the e2e. Next: wire the mailbox into the authorized Federation application (Booksmith) with FIAM session authorization, so display belongs to the authorized app rather than the node's viewer.
5. **Deployment and production.** Mail is not deployed. Commissioning a public mail node, DNS/TLS, a provider-neutral gateway, and the owner's protected release workflow are owner acts; no paid service is activated.
6. **Retention/privacy policy.** The 30-day default is a placeholder; per-tenant retention and erasure (cf. ledger hold on #103) need an explicit policy before any real mailbox is populated.

## 6. Reproduce

```sh
npm --prefix ops/mail/relay test
npm run qa:local
python3 tests/test-mail-compose.py
python3 tests/test-mail-termux.py
```

Manual two-node smoke (loopback, http allowed only for tests):

```sh
# node B (mailbox) and node A (router) each run: node src/main.mjs
# with MAIL_NATIVE_ROUTES_FILE pointing A at B and MAIL_NATIVE_ALLOW_HTTP=1
# viewer (read-only; enter the mailbox token):
#   http://127.0.0.1:PORT_B/v1/mailbox/ui
curl -X POST http://127.0.0.1:PORT_B/v1/mailbox -H "Authorization: Bearer $MAIL_MAILBOX_TOKEN"
```
