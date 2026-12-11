# AIFT Sovereign Cloud — first implementation slice (native, verified)

This document records what was actually implemented and verified on 2026-12-11, what is
only locally tested, and what remains blocked. It does not claim hosted, independent,
physical or production acceptance.

## 1. Reuse inventory (evidence-backed)

| Existing capability | Location | Reuse |
|---|---|---|
| Verified release staging (exact commit, SHA-256 inventory, unauthorized rejection, isolated candidate) | VPS `ops/cortex/stage.py` (PR #70, merged) | Consumed as the only path that turns an accepted bundle into a staged release |
| Private artifact quarantine (draft releases, manifest, replay reservation, secret scan, no execution) | c-848263 `scripts/federation_artifact_intake.py` (PR #29, merged) | Intake/quarantine boundary; not a build or deploy path |
| Public-artifact preflight | AIFT-Forge `scripts/public-artifact-preflight.mjs` | Run on the real Cortex build before staging |
| Kubo/libp2p lab and node enrollment | VPS `ops/network` | Reused as the content-addressed/peer layer; not started here (see blockers) |
| Blue/green patterns for the dashboard | VPS `scripts/aift-bluegreen-sync.sh`, `aift-bluegreen-validate.sh` | Reused as the model for atomic promotion, health gate and drain |
| Static site template and native registry | VPS `templates/static-site`, `scripts/aift-service-registry.sh` | Static bundle serving generalizes the single-HTML template |
| Hermes/Forge/OS orchestration | AIFT-OS, AIFT-Forge, AIFT-Runtime | Not re-implemented; ingestion and execution remain their interfaces |

Duplicates avoided: no second scheduler, identity database, storage daemon or gateway
framework was created. The new modules are adapters/supervisors over existing concepts.

## 2. Implemented modules (all native; no Docker)

```
ops/cortex/serve.py          verified static origin (commit + root digest, ranges,
                            conditional requests, SPA fallback, security headers,
                            blocked admin/storage paths, fail-closed startup)
ops/cortex/promote.py        blue/green promote/rollback with health gate and receipts
ops/gateway/gateway.py       host routing to active.json, rate limits, header/body
                            limits, admin isolation, streaming, WebSocket relay
ops/storage/objects.py       encrypted object storage, resumable uploads, quotas,
                            retention, pins, replication, repair, challenges, backup/restore
ops/artifacts/ingest.py      verified release -> storage -> receipt (fails closed)
ops/acceptance/run.py        runs all suites and prints a JSON tally
ops/profiles.py, profiles.json  declarative native profiles (validate/status/start/stop)
```

Key properties:

* **No public Kubo RPC.** The storage service is the authorization/encryption envelope;
  content identifiers are SHA-256 of plaintext (integrity references, not credentials).
* **Private data never enters public storage.** Ingestion takes a storage token scoped to
  the tenant/class; the public origin serves only a staged, verified release.
* **Fail closed.** The origin refuses to bind unless the marker commit and root digest match.
  Promotion refuses to swap unless the candidate passes `/healthz` with the exact commit
  and digest. A failed candidate leaves the live target untouched.
* **Atomic activation.** `promote.py` swaps `active.json` with `os.replace`; the gateway
  resolves it per request. Rollback restarts the previous verified bundle.
* **Encryption at rest.** AES-256-GCM per chunk with a per-object key sealed to the server
  master secret; plaintext is not written for direct uploads. Resumable chunks are also
  encrypted at rest.

## 3. Acceptance actually executed (local)

`python3 ops/acceptance/run.py` with the staged Cortex bundle exported:

| Suite | Tests | Result |
|---|---|---|
| cortex-origin (incl. real staged bundle: index, deep link, marker, ranges, traversal, symlinks, fail-closed) | 19 | pass |
| cortex-promotion (swap/drain, refusal on bad candidate, rollback) | 3 | pass |
| gateway (routing, admin isolation, 502, 413/431, rate limit, streaming, WebSocket) | 9 | pass |
| object-storage (upload/checksum, authz/tenant isolation, range, duplicate, quota, expiry, resumable, cross-node replication, repair after offline node, challenge, backup/restore) | 11 | pass |
| release-ingest (verified store, tamper/missing abort before storage) | 4 | pass |
| **Total** | **46** | **pass, 0 failures/errors** |

Real artifacts used:

* Cortex build: commit `72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae`, 52 files,
  root digest `36aa14fc5521146504223ee96f161d82f8d35bd81a4d3a42e67763117e8a7d0a`.
* AIFT-Forge preflight: passed (52 files, 8,433,491 bytes, inventory
  `e2ad06854be25f60f6e6c302696fae03c061d2ec7e54385d02bd988935a20eed`).
* Staged with PR #70 `stage.py` into a private store; the staged target is the served root.

## 4. Status distinctions (not conflated)

* **Implemented:** serve, promote, gateway, object storage, ingest, profiles, acceptance runner.
* **Locally tested:** 46 tests above, including two node processes for replication/repair and
  real builds for the origin/promotion path.
* **Hosted tested:** not achieved. No public origin was cut over; the stable hostname still
  serves the Cloudflare Pages build.
* **Independently accepted:** not achieved. No external verifier or ALO'ha acceptance recorded.
* **Physically verified:** not achieved. Replication was demonstrated between two processes on
  one host, not two physically distinct machines. This is not production redundancy.
* **Production deployed:** not achieved. No VPS host access, DNS change or TLS certificate was
  authorized or performed.

## 5. Blockers and exact next actions

1. **No VPS host access/credentials.** To commission: provide authorized SSH/agent access and a
   dedicated data disk; then run `ops/cortex/promote.py` against a staged release and the gateway.
2. **DNS/TLS authorization.** Coordinate with Grok for `mysterion.aifreedomtrust.com` (or an
   isolated acceptance hostname) and certificates. Preserve the Pages deployment as recovery.
   Do not change live routes unilaterally.
3. **GitHub Actions runners unavailable.** The intake workflow's fixture jobs were created with
   zero steps and no runner; the nonexistent `actions/checkout` SHA was fixed and a standalone
   gate added, but no runner executed jobs. Local acceptance is the executable evidence.
4. **Docker daemon unavailable.** `ops/network` Kubo peers were not started; object storage uses
   a native encrypted store. Kubo/libp2p integration remains the next backend adapter, with
   per-node public-key wrapping of object keys (the current deployment uses a shared master
   secret for replication, which must be replaced by per-node key wrapping in production).
5. **Physical redundancy.** Two physically distinct authorized machines are required before the
   word "redundant" is used. Same-host processes are not geographic redundancy.
6. **Android/Termux bootstrap and inference/mail/validator/archive modules** are declared in
   profiles but not implemented here; they must be integrated from their existing repositories.
7. **Studio AI's eight modified files** are not reconstructed and are not claimed recovered.

## 5b. Browser acceptance (local Chromium, gateway + verified origin)

Playwright Chromium 160 headless, desktop 1280x900 and mobile 390x844, through the gateway:

- App shell mounted: `#root` rendered 10,136 characters of text in both viewports.
- Deep link `/library` mounted through the SPA fallback (root mounted, no 404).
- `/release-marker.json` returned commit `72f3f92…d1ae` and the correct repository.
- Zero HTTP responses >= 400; no failed asset loads.
- CSP blocked two third-party resources from the accepted build:
  `https://cdn.gpteng.co/gptengineer.js` (builder beacon) and
  `https://fonts.googleapis.com/css2?family=Cinzel...` (external font).
  The application still rendered; the font fell back. The correct remediation is to
  remove the builder script from the build and self-host the font, then re-run
  Forge preflight, re-stage, and re-promote. CSP was intentionally not relaxed.

## 6. Reproduce

```sh
export AIFT_CORTEX_STAGE=/path/to/staged/release
export AIFT_CORTEX_COMMIT=72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae
python3 ops/acceptance/run.py
python3 ops/profiles.py validate --profile production
python3 ops/profiles.py status --profile production
```

Promote a verified bundle (gateway must read `active.json`):

```sh
python3 ops/cortex/promote.py --runtime /var/lib/aift/runtime --app mysterion-cortex \
  --bundle /path/to/staged/release --expected-commit <sha> --expected-digest <sha256> \
  --candidate-port 8082
```

Ingest a verified release (all artifacts verified before any upload; no receipt on failure):

```sh
python3 ops/artifacts/ingest.py --manifest manifest.json --source-dir ./release \
  --storage http://127.0.0.1:8090 --token "$TOKEN" --tenant alice --out receipt.json
```