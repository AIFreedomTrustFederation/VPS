# ops/mail: Federation mail (Mox + signed relay)

- `compose.yml`: Mox MTA and the relay, host networking, digest-pinned images, no secrets.
- `relay/`: dependency-free Node 22 service, `POST /v1/send` (gateway), `POST /v1/deliver` (native node-to-node), `POST /internal/mox-webhook` (Mox), `GET /v1/mailbox` (authenticated mailbox view), `GET /healthz`. Tests: `npm --prefix ops/mail/relay test`.
- `mox/*.template`: target settings to merge into the config `mox quickstart` generates on the host. DKIM keys are generated on the host and never committed.
- `termux/`: native Termux (Android, no Docker, no root) bring-up: installer with SHA-256-verified Mox, `preflight` (can this node deliver?), start/stop, and a loopback mode that proves Worker→relay→Mox→local mailbox with no mail leaving the phone. See [`termux/README.md`](termux/README.md).
- `scripts/`: secret file creation (never prints values), kill switch, 45-minute queue expiry.

## Native delivery (AetherPost vertical slice)

`/v1/deliver` accepts the same signed envelope and policy as `/v1/send` and persists the message to the recipient's mailbox instead of handing it to Mox, so two relays can exchange a real message over authenticated HTTP with no SMTP, port 25 or public IP. `/v1/send` routes recipients whose domain matches a configured native route (`MAIL_NATIVE_ROUTES_FILE`) to that relay and never falls back to Mox; an unreachable mailbox node is a hard 502.

- `src/mailbox.mjs`: durable per-message files keyed by SHA-256 of the exact body (retries and replays dedupe), 0700 directory / 0600 files, retention via `MAIL_MAILBOX_RETENTION_DAYS` (default 30).
- `src/native-delivery.mjs`: signs with the receiving node's secret, retries 3 times, treats a receiver 409 replay as success (already persisted).
- `GET /v1/mailbox` (bearer `MAIL_MAILBOX_TOKEN_FILE`): the authorized mailbox view; bodies are returned only to the token holder. Relay state files remain body-free.
- Viewer: `GET /v1/mailbox/ui` serves a read-only shell with no message data and a strict CSP; `/v1/mailbox/ui.js` and `/v1/mailbox/ui-main.js` are the tested render/wiring modules (all fields HTML-escaped). Authorization is the same mailbox bearer token.
- Env: `MAIL_NATIVE_ROUTES_FILE` (JSON `{domain, url, secretFile, from?}`; https unless loopback `MAIL_NATIVE_ALLOW_HTTP=1`), `MAIL_MAILBOX_TOKEN_FILE`, `MAIL_MAILBOX_DIR` (default `/var/lib/aift-mailbox`).

Verified locally: `npm --prefix ops/mail/relay test` (53 tests, including a two-real-process e2e with SIGKILL interruption, restart persistence, replay rejection, no SMTP fallback and viewer display). Not deployed; see `docs/aetherpost-vertical-slice.md`.

**Primary production infrastructure candidate:** Federation-owned Mox + signed relay. Commission a qualified public mail node, encrypted recovery peer and provider-neutral gateway path first. Cloudflare free mail ([pilot documentation](../../docs/federation-mail-cloudflare.md), `cloudflare/mail-worker/`) is an optional limited transitional transport. Do not claim sovereign production until real independent SMTP, delivery authentication and recovery acceptance pass.

Nothing here is deployed. Install, DNS, provider requests, warm-up and rollback:
[`docs/federation-mail-runbook.md`](../../docs/federation-mail-runbook.md).
