# aift-mail (Cloudflare Worker scaffold, free plan)

**Deployed 2026-12-08 with the kill switch ON** (section 12 of the design). Design, DNS changes, approvals and acceptance tests are in
[`docs/federation-mail-cloudflare.md`](../../docs/federation-mail-cloudflare.md).

One Worker, three handlers:

| Handler | What it does |
| --- | --- |
| `fetch` | `POST /v1/send`: the relay policy ported from `ops/mail/relay` (HMAC + timestamp window, replay cache, single-recipient / fixed-sender / plain-text / allow-listed-link policy, per-recipient and daily caps, kill switch), then `env.EMAIL.send()`. `GET /healthz` returns only `ok` or `disabled`. |
| `email` | Email Routing inbound: allow-listed addresses only, metadata-only record in D1, forward to one verified destination. No MIME parsing (free-plan 10 ms CPU). |
| `scheduled` | Daily prune of the replay cache and send history. |

State is in D1 (`migrations/0001_init.sql`); every replay / budget decision is one atomic SQL statement.
Recipients are stored only as keyed hashes. No secret is in the repo: `MAIL_RELAY_HMAC_SECRET`,
`MAIL_RELAY_HASH_KEY` and `MAIL_FORWARD_TO` are Worker secrets.

`src/policy.mjs` is a byte-for-byte port of `ops/mail/relay/src/policy.mjs` (plus a 3-line header);
`test/policy-parity.test.mjs` fails if the two diverge.

```sh
npm --prefix cloudflare/mail-worker test          # 52 tests, no network, no secrets
# build check only (does not deploy):
cd cloudflare/mail-worker && npx wrangler@4.172.1 deploy --dry-run --outdir /tmp/out
```

D1 tests use `node:sqlite` (real SQLite) and are skipped, not failed, on a Node without it.

Cross-repo local e2e with the gateway sign-up code (no network):
`GATEWAY_DIR=<www checkout>/.github/federation-mcp-candidate node cloudflare/mail-worker/e2e/gateway-signup.e2e.mjs`
