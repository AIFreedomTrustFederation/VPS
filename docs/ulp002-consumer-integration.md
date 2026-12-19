# ULP-002 consumer integration (VPS release/runtime path)

Monolithic0de remains the only authority. This document records the VPS
consumers that now execute protected work inside a mandatory 600-second lease
session, and the environment they need. A consumer is a client: it never
grants itself a lease and never bypasses the AS.

## Shared client

`ops/ulp002/client.py` (stdlib only) and `ops/ulp002/enforce.py` provide:

- OAuth refresh-token exchange (the access token is short-lived; the refresh
  token is stored in a 0600 JSON file and rotated atomically).
- MCP `tools/call` against the AS, with one refresh retry and fail-closed
  behavior on 401/503.
- `lease_session(scope, revision, operations)` context manager: acquire a
  lease, run the block, release in `finally`; a release failure is recorded
  and re-raised so the caller cannot claim a clean release.
- `require_lease` defense-in-depth for scope/revision/operations/state; the
  AS still re-validates the delegation, principal, fencing, expiry and
  revocation on every call.

Credentials: `ULP002_BASE_URL`, `ULP002_CLIENT_ID`, `ULP002_TOKEN_FILE`.
The token file is JSON with `refresh_token`, optional `access_token`,
`expires_at` and `client_id`, mode 0600. Never log tokens. The broker also
honors `ULP002_ALLOW_NO_LEASE=1` only for local fixtures; production must set
`ULP002_BASE_URL` and must not set the escape hatch.

## Sovereign runner (`ops/sovereign-runner/main-release-broker.py`)

Before the publish command, the broker acquires a lease for scope
`deploy:publish`, revision the commit, operations `publish`. The lease id,
fencing, scope, revision and state are added to the v2 receipt. The lease is
released in a `finally` after the receipt/ledger finish. If acquisition,
refresh, inspection or the AS denies the lease, the broker writes a FAILED
receipt and does not run the publish command. The broker reads the actual
main tip after a publish and rolls back when it moved.

Environment: `ULP002_BASE_URL`, `ULP002_CLIENT_ID`, `ULP002_TOKEN_FILE`.
The token file must be readable by the broker service account (0600 owner).
The broker's publish command receives no lease token; the broker holds the
lease and the receipt is the accountability record.

## Cortex promotion (`ops/cortex/promote.py`)

When `--ulp002-base`/ULP002 env is configured, `main` acquires a
`deploy:cortex`/promote lease for `--expected-commit` before calling
`promote`, passes the lease view into the promotion receipt, and releases it
after the promotion exits. If acquisition fails, the CLI exits 6 before any
candidate is started. Without ULP002 configuration, the old local path is
available for fixtures only.

## Mail relay (`ops/mail/relay`)

`ulp002.mjs` is a stdlib-only client (global fetch) with refresh and MCP
calls. `handleSend` acquires a `mail:send`/send lease for the request id,
calls `mox.send`, and releases the lease after the handoff. If the lease is
denied or unavailable, the relay returns 503 and does not send. The lease id,
fencing and release status are logged with the send; a release failure is
logged and the 600s lease remains authoritative until expiry (the message
is already queued, so the relay does not claim a clean release it did not
observe).

Environment: `ULP002_BASE_URL`, `ULP002_CLIENT_ID`, `ULP002_TOKEN_FILE`
(0600 JSON). The relay should run as a dedicated account with the token file
readable only by it.

## Tests

- `tests/ulp002_fake_as.py` + `ops/sovereign-runner/test_sovereign_runner.py`
  - broker lease success records the real-shaped lease and releases it;
  - broker denial fails closed before the publish and writes FAILED.
  - 35 broker/worker tests pass.
- `ops/cortex/test_promote_lease.py` - the cortex CLI acquires/releases the
  deploy:cortex lease and passes it to `promote`; 1 test passes.
- `ops/mail/relay/test/ulp002.test.mjs` - the JS client acquires/releases a
  mail:send lease and fails closed on denial; 49 relay tests pass.

## Not integrated here

The gateway/Booksmith, Biozoe, CircleUnchain and Aetherion consumer lanes,
real consumer credentials/AS enrollment, production CI deployment and the
temporary Cloudflare Tunnel as a systemd unit remain outstanding. The public
ULP-002 origin has been exercised by an external browser (see the HFS-10.3
record), but that flow used the AIFT-OS client and a local E2E fixture; the
VPS broker/cortex/mail wrappers were verified against the fake AS, not yet
against the public AS with real service credentials.