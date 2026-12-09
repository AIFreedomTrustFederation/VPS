# ops/mail: Federation mail (Mox + signed relay)

- `compose.yml`: Mox MTA and the relay, host networking, digest-pinned images, no secrets.
- `relay/`: dependency-free Node 22 service, `POST /v1/send` (gateway), `POST /internal/mox-webhook` (Mox), `GET /healthz`. Tests: `npm --prefix ops/mail/relay test`.
- `mox/*.template`: target settings to merge into the config `mox quickstart` generates on the host. DKIM keys are generated on the host and never committed.
- `termux/`: native Termux (Android, no Docker, no root) bring-up: installer with SHA-256-verified Mox, `preflight` (can this node deliver?), start/stop, and a loopback mode that proves Worker→relay→Mox→local mailbox with no mail leaving the phone. See [`termux/README.md`](termux/README.md).
- `scripts/`: secret file creation (never prints values), kill switch, 45-minute queue expiry.

Proposed production path (not deployed): GitHub + Cloudflare free plan, see
[`docs/federation-mail-cloudflare.md`](../../docs/federation-mail-cloudflare.md) and `cloudflare/mail-worker/`.
This directory is then the reference implementation, dev/test and backup path.

Nothing here is deployed. Install, DNS, provider requests, warm-up and rollback:
[`docs/federation-mail-runbook.md`](../../docs/federation-mail-runbook.md).
