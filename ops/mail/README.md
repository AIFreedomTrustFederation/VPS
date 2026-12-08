# ops/mail: Federation mail (Mox + signed relay)

- `compose.yml`: Mox MTA and the relay, host networking, digest-pinned images, no secrets.
- `relay/`: dependency-free Node 22 service, `POST /v1/send` (gateway), `POST /internal/mox-webhook` (Mox), `GET /healthz`. Tests: `npm --prefix ops/mail/relay test`.
- `mox/*.template`: target settings to merge into the config `mox quickstart` generates on the host. DKIM keys are generated on the host and never committed.
- `scripts/`: secret file creation (never prints values), kill switch, 45-minute queue expiry.

Nothing here is deployed. Install, DNS, provider requests, warm-up and rollback:
[`docs/federation-mail-runbook.md`](../../docs/federation-mail-runbook.md).
