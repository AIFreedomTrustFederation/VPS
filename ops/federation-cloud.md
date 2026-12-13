# AIFT Sovereign Cloud — first implementation slice (native, verified)

This document records what was actually implemented and verified on 2026-12-11, what is
only locally tested, and what remains blocked. It does not claim hosted, independent,
physical or production acceptance.

## 1. Reuse inventory (evidence-backed)

| Existing capability | Location | Reuse |
|---|---|---|
| Verified release staging (exact commit, SHA-256 inventory, unauthorized rejection, isolated candidate) | VPS `ops/cortex/stage.py` (PR #70, merged) | Consumed as the only path that turns an accepted bundle into a staged release |
| Private artifact quarantine (draft releases, manifest, replay reservation, secret scan, no execution) | c-848263 `scripts/federation_artifact_intake.py` (PR #29 merged at `e4beda1b`; hosted fixture/gitleaks/verify failing; see integration ledger) | Intake/quarantine boundary; not a build or deploy path |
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
* **Encryption at rest.** AES-256-GCM per chunk with a per-object key sealed to the owning node's X25519 public key
  (libsodium SealedBox); there is no shared master secret; plaintext is not written for direct uploads. Resumable chunks are also
  encrypted at rest. Kubo v0.43.2 runs natively (pinned to the verified OCI index digest
  `sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b`) and stores/pins
  ciphertext chunks by CID; reads fall back to Kubo when a local chunk is missing.

## 3. Acceptance actually executed (local)

`python3 ops/acceptance/run.py` with the staged Cortex bundle exported:

| Suite | Tests | Result |
|---|---|---|
| cortex-origin (incl. real staged bundle: index, deep link, marker, ranges, traversal, symlinks, fail-closed) | 19 | pass |
| cortex-promotion (swap/drain, refusal on bad candidate, rollback) | 3 | pass |
| gateway (routing, admin isolation, 502, 413/431, rate limit, streaming, WebSocket) | 9 | pass |
| object-storage (upload/checksum, authz/tenant isolation, range, duplicate, quota, expiry, resumable, cross-node replication, repair after offline node, challenge, backup/restore) | 13 | pass |
| release-ingest (verified store, tamper/missing abort before storage) | 4 | pass |
| **Total** | **49** | **pass, 0 failures/errors** |

Real artifacts used:

* Cortex build: commit `72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae`, 52 files,
  root digest `36aa14fc5521146504223ee96f161d82f8d35bd81a4d3a42e67763117e8a7d0a`.
* AIFT-Forge preflight: passed (52 files, 8,433,491 bytes, inventory
  `e2ad06854be25f60f6e6c302696fae03c061d2ec7e54385d02bd988935a20eed`).
* Staged with PR #70 `stage.py` into a private store; the staged target is the served root.

## 4. Status distinctions (not conflated)

* **Implemented:** serve, promote, gateway, object storage, ingest, profiles, acceptance runner.
* **Locally tested:** 49 tests above, including two node processes for replication/repair and
  real builds for the origin/promotion path.
* **Hosted tested:** not achieved. No public origin was cut over; the stable hostname still
  serves the Cloudflare Pages build.
* **Independently accepted:** not achieved. No external verifier or ALO'ha acceptance recorded.
* **Physically verified:** not achieved. Replication was demonstrated between two processes on
  one host, not two physically distinct machines. This is not production redundancy.
* **Production deployed:** not achieved. No authorized VPS/DNS/TLS change was performed.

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

## 7. Corrections and current execution (2026-12-11)

The previously tested 52-file bundle's root digest is
`36aa14fc5521146504223ee96f161d82f8d35bd81a4d3a42e67763117e8a7d0a`; the earlier
`baf2ccb0…` value used a different digest construction and is superseded.

* **Cortex rebuild.** Commit `6283f63b7f322fda137786e2b60f4f8116fe53fc`, 55 files, root digest
  `422fae372e29e1a7caf094666c4df78b09829ce5e0e01f454a6f4519c9186eca`. Forge preflight passes
  (inventory `7b25a825a230ca6582278e53661f742270160bd6e01bd29e4c5222e49fa99cb2`,
  8,478,699 bytes). The GPT Engineer beacon and Google Fonts are gone; Cinzel is self-hosted
  under OFL with its license. Strict CSP is preserved. Staged flat with `release-marker.json`;
  the origin refuses any other commit/digest.
* **Browser acceptance.** Chromium 160 through the gateway, desktop 1280x900 and mobile 390x844:
  app shell mounted (10,136 characters), `/library` deep link mounted, marker returns the new
  commit, 0 failed requests, 0 HTTP >= 400, 0 console errors. No external font or builder
  request is made.
* **Storage.** 13/13 tests pass, including per-node X25519 sealed DEKs (no shared master),
  proof that a wrap to a third node cannot be opened by either replica, and native Kubo
  0.43.2 add/read-through (a local chunk is deleted and re-fetched by CID). The Compose module
  generator produces a valid config with health checks, dependency ordering, memory/CPU limits,
  `unless-stopped` restart and 20s graceful shutdown; `profiles.py supervise` restarts unhealthy
  units (max 3) and stops gracefully on SIGTERM.
* **CI.** PR #71 merged at `c30c371c5c5f3e47aee1d56215f8f012e212e722`; its hosted Local QA and
  source-evidence checks passed. PR #72 (per-node sealed keys, native Kubo, Compose modules,
  supervised restart) merged at `dd9a00d80cd8cd0497305d13e613500d6b5495ee`. This branch pins
  Kubo v0.43.2 by digest, writes private metadata owner-only (0600), and removes the unused
  test master seam: 14/14 object-storage tests (including the new permissions test and native
  Kubo read-through), 49/49 full acceptance with rebuild `6283f63`/`422fae37`, and 1/1 Compose
  profile test. PR #30 (Cortex hygiene) is open with red gitleaks/verify jobs and expired logs;
  local lint, typecheck, build and preflight pass. Do not merge #30 until its checks are
  repaired/re-run.
* **Host blocker.** The enrolled key `/opt/data/aift-ssh/hermes-vps-ed25519` is present
  (`SHA256:jmlUQc/rb/CQwiGlfzP6RSH50PvLdPO+ZWJZtasitfw`), but `vps.aifreedomtrust.com` has no
  public A/AAAA/CNAME record, no SSH user/IP is recorded here, and the terminal backend is
  local (`TERMINAL_ENV=local`). Live VPS commissioning and a second physical storage machine
  therefore remain blocked pending a resolvable host/IP/user or an isolated acceptance hostname.
  The Pages deployment is preserved as recovery.
* **Status.** Implemented and locally tested (50 automated tests: 49 acceptance + 1 Compose,
  including per-node key isolation, private metadata permissions, and native Kubo 0.43.2
  read-through; plus browser acceptance). Hosted, independently accepted, physically verified
  and production deployed are not claimed.

## 8. Ephemeral worker and trusted main-only release broker (2026-12-12)

The VPS repo now implements the privileged execution side that c-848263 PR #33
cannot use safely on a persistent release runner:

- `ops/sovereign-runner/worker.py` — ephemeral build worker. Each job gets a
  fresh 0700 workspace, rlimits (CPU/memory/pids), optional `systemd-run`
  (`MemoryMax`, `CPUQuota`, `TasksMax`, `PrivateNetwork`, `ProtectSystem=strict`,
  `PrivateTmp`, `ReadWritePaths`) and `unshare -n`; it drops broker secrets,
  writes a 0600 log, copies only regular-file artifacts, and writes a receipt
  with hashes/sizes but never the command line, environment or log contents.
  `isolation=on` fails closed without systemd-run/unshare; `auto` uses them when
  available; `off` is explicit local-fixture mode only.
- `ops/sovereign-runner/main-release-broker.py` — trusted main-only executor.
  It requires `refs/heads/main`, compares the commit with the remote main tip,
  validates the bundle id and SHA-256 with the pinned
  `cortex-bundle-digest.sh`, rejects symlinked/tampered/over-size bundles,
  stages a fresh private copy, re-digests it, runs the trusted publish command
  with a scrubbed environment, and writes a receipt. A failed publish, feature
  branch, stale commit, digest mismatch or tampered bundle leaves no receipt.
  GitHub-style HMAC webhook verification is included; secrets never appear in
  the receipt or logs.
- `ops/sovereign-runner/cortex-bundle-digest.sh` — vendored pinned digest script
  from c-848263 PR #33.
- `ops/profiles.py` / `ops/profiles.json` — `aift-os-worker` is now an implemented
  ephemeral unit in the `compute` profile, not auto-started; `status` shows it
  as implemented/not auto-started. `profiles.py` no longer passes `--port` to
  unitless units.

Local evidence: `python3 -m unittest ops.sovereign-runner.test_sovereign_runner` —
13/13 pass, covering valid main publish, feature branch, stale commit, digest
mismatch, tampered bundle, failed publish, webhook valid/invalid signature, and
worker success/failure/timeout/invalid job/symlink artifact. The c-848263 PR #33
local suite remains 9/9; its installer still skips `aift-cortex-release` because
release isolation remains an open blocker until the broker is proven on the VPS.

The broker is not a substitute for branch protection, review, environment
protection or production acceptance. It also does not commission the VPS: the
host blocker in section 7 still stands (no resolvable `vps.aifreedomtrust.com`,
no recorded SSH user/IP, local terminal backend). Real isolation, worker
enrollment, host restart, interrupted build and production acceptance require
authorized VPS access; no paid service is activated.

### 8.1 Security correction candidate (PR #76; not commissioned)

The original section above describes the merged #75 baseline. PR #76 supersedes
its execution assumptions, but is **not** live infrastructure.

- `worker.py`: explicit job identity, contained relative paths, allowlisted
  environment, non-root systemd service configuration, service-owned deadline
  and cgroup kill policy. Fixture mode is not a sandbox. Workspaces are retained
  if systemd stop cannot be confirmed; failed jobs do not export artifacts.
  Receipts are owner-private, atomic and non-overwriting.
- `main-release-broker.py`: publication is explicitly disabled unless the
  operator supplies `--enable-publish`. A separate verifier authorization
  key must authenticate the exact repository/ref/source SHA/bundle ID/bundle
  SHA-256/verification receipt digest/expiry. The key is read from an
  owner-private file, not argv. The broker holds an exclusive local release lock
  and fsyncs a per-commit reservation before attempting publication. A failed
  or interrupted attempt must be reconciled by an operator; do not delete
  reservations automatically or interpret an absent receipt as proof that no
  external effect occurred.
- The live main lookup reuses the existing AIFT-OS Federation App client
  (App 5861093) at reviewed source checkpoint
  `4091519872a7f7a63def8ebe98d1ff50b5f1b48e`. The broker requires an
  operator-managed, clean, pinned AIFT-OS checkout via `--aift-os-root` and
  its existing owner-private PEM via `--app-key-file`. The client requests
  the existing READ permission profile for Cortex only, verifies installation
  and token scope, and the broker re-reads exact main before publish. It does
  not grant the worker the PEM or a write token. Do not place the checkout,
  PEM, authorization key, broker state or bundle store under build-controlled
  paths.
- `--fixture-mode --repo-url /absolute/local/test/repo` is for regression
  tests only. Live mode rejects remote overrides; fixture mode rejects App and
  publish credential files and emits an explicitly fixture-only receipt.
  `--authorization-key-file` and `--state` are required in both modes.
  The state directory must already exist and be owner-private.
- Local QA explicitly runs `python3 -B -m unittest discover -s
  ops/sovereign-runner -p 'test_sovereign_runner.py' -v`. App-ref tests use
  a fake API, not live installation authentication. The 28-test predecessor
  at `926e7d4c` passed both hosted workflows (49057642156 and 49057642219);
  the App adapter increment adds three regression methods, and requires new
  exact-head QA and independent review.

The existing AIFT-OS evidence framework supports enrolled producer keys,
distinct verifier signatures and append-only receipts. The current broker
authorization HMAC binds an asserted verification receipt digest; it does
**not** establish that the actual bundle was independently built, verified
and countersigned. Integrating and commissioning that verifier/issuer, the
existing App controller and Cortex PR #33 remains a release gate. A signed
request alone, a local fixture receipt or a green source check does not
authorize production. Do not register the privileged Cortex runner, enable
publication, activate billing, or provision production secrets to this candidate
until the security, physical host, exact bundle provenance, protected main,
independent acceptance and operator authorization gates are met.

### 8.2 Independent sovereign bundle provenance (PR #76 candidate)

Live broker invocation now additionally requires `--provenance`,
`--producer-keys`, and `--verifier-keys`. The operator must provision two
separate trusted public-key directories, one enrolled Ed25519 PEM per host
(named `<host-id>.pem`), using the existing pinned AIFT-OS
`evidence.TrustedKeys` registry. Neither key identities nor enrolled host
identities may overlap. Private signing keys stay on their respective hosts.
A local fixture cannot supply live provenance or credentials.

The provenance JSON contains exactly `producer` and `verifier` envelopes,
each with `statement` and base64 Ed25519 `signature`. Use the existing
AIFT-OS `evidence.Signer.sign(evidence.canonical(statement))`. Both
statements include the exact request subject (`repository`, `ref`,
`sha`, `bundle_id`, `bundle_sha256`), `host`, `key_id`,
integer UTC epoch seconds `completed_at`, and `outcome: "PASS"`.
Producer schema: `aift.cortex.build-evidence.v1`. Verifier schema:
`aift.cortex.bundle-verification.v1`, with additionally
`producer_envelope_sha256` (SHA-256 of canonical signed producer envelope)
and `checks`: all of `source_binding`, `bundle_digest`,
`dependency_lock`, `tests`, `secret_scan`, `browser_acceptance`
must be true. The independent verifier must really execute its checks;
do not issue a PASS on assertions or a fixture. The broker rejects stale
envelopes (over one hour), incorrect subject, missing checks, overlapping
roles and invalid signatures. The HMAC release authorization must bind
`verification_receipt_sha256` to the canonical signed verifier envelope,
not an arbitrary digest. Both signature checks run again before publication.

This is a broker-specific authorization boundary, not a new general
completion-credit rule or proof of live host independence. The existing
AIFT-OS receipt/CI-credit rules are unchanged. No production verifier issuer,
enrollment, live App token or broker host has been commissioned by this
change. The regression suite uses freshly generated real Ed25519 signatures
and synthetic registry/API fixtures; it does not establish actual trust
registry deployment or independent execution. Production stays disabled.

### 8.3 Executable independent check runner (unsigned)

`ops/sovereign-runner/verify-cortex.py` runs the concrete Cortex release
checks, not a user-supplied list of successful check names. Use only a
dedicated non-root verifier account on an authorized disposable,
network-restricted host with no broker, App, signing or publication keys
available to the build. The command does not itself establish OS isolation.
Provision authenticated complete local Cortex and Forge mirrors, Node 22,
an offline npm cache, checksum-verified gitleaks 8.30.1, Playwright 1.63.0
and its preinstalled Chromium cache. Cache locations and tool binaries must
be operator controlled. The candidate directory is read-only to the runner.

The runner clones and integrity-checks full Git mirrors, checks out exact
Cortex SHA and existing Forge pin, scans all mirror refs, installs locked
dependencies offline without lifecycle scripts, executes all existing Node
regressions plus lint/typecheck/build, runs the pinned Forge preflight,
recreates the full release bundle and compares its exact digest to the
producer's bundle, then executes the existing real browser checks against
loopback preview of the rebuilt bytes. It rechecks the candidate and
preflight inventory after browser execution. Non-reproducible bytes or any
failed check reject the candidate; no automatic downgrade is allowed.

The CLI requires `--subject` (exact repository/ref/sha/bundle_id/
bundle_sha256 JSON), `--source-mirror`, `--forge-mirror`, `--bundle`,
`--npm-cache`, `--browser-cache`, `--gitleaks`, and explicit
`--isolated-verifier`. Its successful output is
`UNSIGNED_CHECKS_PASSED`, with `release_authorized: false`.
It cannot sign or publish. A separately commissioned trusted supervisor
must authenticate the actual execution, not merely consume a JSON file
from an untrusted worker, before signing the section 8.2 envelope. That
supervisor, key enrollment, actual independent full Cortex rebuild,
browser runtime and protected release integration remain outstanding.
Canonical QA exercises real local Git, digest and process primitives
with synthetic fixtures; it does not execute the complete live Cortex
verifier on a physical host.

### 8.4 Supervised verifier observation (not signing authority)

`ops/sovereign-runner/supervise-verifier.py` adds a root-operator-only
systemd launch path for the existing unsigned verifier, with a distinct
dedicated non-root account, private network and tmp, read-only host filesystem,
no inherited credentials, explicit npm-cache write scope, cgroup kill policy,
resource limits, bounded captured output and a hard deadline. Paths to trusted
runner/tools, read-only inputs and the cache parent must be root-owned with no
group/other write permission or symlink ancestors. Use the actual resolved
Python executable, not a symlink, with Playwright preinstalled in its trusted
environment. The npm cache is private to the dedicated verifier user. Do not
reuse a credential-bearing account or mount secrets on the verifier host.

The supervisor validates the report's exact subject, policy, check set and
execution time, and emits `OBSERVED_UNSIGNED_REPORT` with
`signature_issued: false` and `release_authorized: false`. It does not
read or use a signing key. The `--commissioned-boundary` flag is an
operator acknowledgment, not a proof of commissioning.

**Signing remains deliberately blocked.** Repository-controlled code executes
under the same UID as the verifier runner and may be able to tamper with
that runner or forge its output; systemd process isolation from the host does
not establish a trust boundary between the runner and its child workload.
A trusted separate-identity check orchestrator or equivalent independently
verified isolation is required before automated countersigning. Do not sign
an observed report merely because the service exited zero. The local tests
exercise real bounded subprocess capture and report rejection plus mocked
systemd command wiring; they do not establish live cgroup or host acceptance.

### 8.5 Private artifact transport into quarantine (candidate)

The operator-only `ops/artifacts/cortex_transfer.py` adapter reuses the
existing authenticated encrypted Sovereign Cloud object service at
`/v1/objects`. No new storage daemon, external artifact service, runner
credential, or public gateway is introduced.

On a commissioned trusted transfer host, freeze an owner-private bundle
snapshot with no concurrent writers. Supply the separately authenticated
exact subject JSON (repository/ref/sha/bundle_id/bundle_sha256) and an
owner-private tenant token file. The adapter accepts only loopback HTTP
origins, rejects redirects and disables proxy inheritance; use the existing
approved secure transport to connect remote storage to loopback. Do not expose
the storage endpoint directly on the public internet. Build workers must not
receive the storage tokens or write into the privileged quarantine root.

`export --subject SUBJECT --storage LOCAL_ORIGIN --token-file WRITER_TOKEN
--directory PRIVATE_FROZEN_BUNDLE` verifies the exact source and release
markers, whole-bundle digest, safe regular-file inventory and size limits,
uploads nonempty files as content-addressed objects, reads each back and
checks exact bytes, then stores and reads back the canonical manifest.
An empty file is represented by its empty SHA-256 without uploading an empty
object. The output is `STORED_AND_READ_BACK`, with a manifest digest and
`release_authorized: false`.

`restore --subject SUBJECT --storage LOCAL_ORIGIN --token-file READER_TOKEN
--directory PRIVATE_QUARANTINE_ROOT --trusted-manifest-sha256 DIGEST` requires
the manifest digest conveyed through an independently authenticated control
channel. It verifies the manifest's exact subject, all bounded object hashes,
rejects traversal, case collisions, special files and replacement, then
checks the whole reconstructed bundle before publishing the directory into
the private quarantine root under a local lock. It does not write into the
broker's release store, run archived code or activate public routes.
The output is `QUARANTINED_NOT_ACCEPTED`, not production acceptance.
Partial storage uploads may remain after failure; operator quota and retention
management is required. Content addressing detects changes but does not prove
write-once retention or cross-host availability.

Five additional tests exercise the existing real loopback encrypted storage
process using synthetic tenant credentials: round trip, duplicate refusal,
tampering, symlinks, tenant/read-only permissions, path traversal, subject
binding and credential-file/origin restrictions. These tests are not live
multi-host storage acceptance. Separate trusted check orchestration,
signed producer/verifier evidence, authenticated control-channel binding,
private intake migration, protected broker publication, and physical
commissioning remain outstanding. No automatic signing or publication.

### 8.6 Existing promotion and rollback hardening (candidate)

The existing `ops/cortex/promote.py` now requires the exact accepted origin
digest at promotion, rejects reuse of the active origin port, writes state
using an owner-private temporary file and fsync/atomic replacement, records
the previous release's digest, and compares the previous bundle to that digest
before rollback. Legacy state without a previous digest requires authorized
operator reconciliation; do not silently accept recomputed tampered bytes.
Three new negative regressions cover mutated rollback bytes, missing digest
and active-port collision. Canonical QA executes the existing local promotion
suite including its real loopback origin tests.

This is a local publication primitive hardening increment, not the final
broker integration. The trusted broker still needs an authorized immutable
handoff to the existing staging and promotion code, protected publication
policy, an authenticated independent verifier, serialized promotion ownership,
safe process identity and recovery, real gateway routing, browser checks,
physical host commissioning and production approval. Do not activate a
production origin from the candidate.

QA checkpoint e22d4963: 46 worker/broker tests and 5 transfer tests passed in
run 49059711710, but the final checkout-integrity gate failed. The log does not
identify the exact dirty file or mismatch. A local minimal reproduction
demonstrated that Python -B is not inherited by child interpreters; the job
now exports PYTHONDONTWRITEBYTECODE=1 and reports the reason for SHA or
dirty-tree rejection without weakening either gate. New-head QA is required.

### 8.7 Serialized local promotion and origin identity (candidate)

Both promotion and rollback CLI operations now take the same exclusive
per-application lock in an operator-managed runtime directory. Existing
malformed, unsafe or unreadable active state is rejected instead of
interpreted as an empty deployment. State records the Linux boot ID,
process start ticks and UID of each new origin. Prior origin draining
requires a Linux pidfd, matching recorded identity and exact origin argv;
an unknown or legacy identity is left untouched for operator reconciliation.
The origin receives a fresh environment, and the health probe also checks
that the candidate process is still running. Three additional regressions
exercise lock contention, stale/unrelated process identity and corrupt
active state. The CLI lock does not prevent independent callers that bypass
the CLI, and the state and runtime ancestry must remain operator controlled.

This does not establish a production process supervisor, durable origin
recovery after a host reboot, actual gateway routing or independently
authenticated health responses. A failed state write after process launch
requires reconciliation; do not assume the active origin was unchanged
after an uncertain transition. No production origin or signing authority
is commissioned by this candidate. Exact-head hosted results and
independent review are required before integration.

### 8.8 Fixed broker-to-Cortex private staging (candidate)

The broker now supports `--stage-store /absolute/private/staging` as a
mutually exclusive alternative to the old fixture-only `--publish-command`.
Live shell publication is prohibited. The fixed handoff invokes the existing
`ops/cortex/stage.py` through an isolated Python interpreter, with the
preflight digest derived from the already verified whole-bundle private
copy. It retains the main-ref, authorization, provenance, reservation and
inventory checks, requires a separate owner-private staging root and
serializes staging with an exclusive lock. It copies only the approved dist
inventory, never activates a route, and emits
`aift.cortex.broker-stage-receipt.v1`, `STAGED_NOT_PUBLISHED`,
`release_authorized: false`. The existing explicit broker enable flag is
still required; it is not permission to publish. Stage and broker roots
must be operator-controlled and separate from active origins. Failed
reservations require reconciliation before any retry.

Three added regression methods exercise real existing staging inventory
validation through the fixture broker, rejection of a bad inventory despite
a matching outer digest, and live shell prohibition before credentials are
loaded. No automatic promotion, independent live signature, external App
authentication, or public route activation is implied. Existing canonical
Cortex production recovery remains unchanged. The previous 58f53a9d
checkpoint passed both hosted workflows (49060133959 / 49060133941),
including the final clean-checkout gate; this new candidate requires
fresh exact-head QA and independent review.

### 8.9 Tenant-scoped Cortex storage identity (candidate)

Cortex now requires the explicit tenant-v1 object API:
`POST /v1/tenant-objects` and
`GET /v1/tenant-objects/<plaintext-sha256>`. The authenticated tenant
and plaintext digest are domain-separated into a distinct SHA-256 storage
identifier. The manifest remains a plaintext-integrity reference; the
client requires the tenant-v1 response marker and verifies all bytes on
readback. Tenants storing identical bytes receive separate encrypted object
records and can neither read nor overwrite the other's record through the
scoped interface. Legacy object URLs, data and AES-GCM associated data are
unchanged; legacy cross-tenant duplicate uploads now fail with 409 instead
of returning another tenant's metadata. Quota admission is serialized with
creation; idempotent duplicate uploads need no additional quota. Replication
validates identity and rejects existing ownership/content conflicts before
metadata replacement.

This is an additive API, not an in-place migration or deletion of legacy
objects. Earlier Cortex transfer manifests stored only through legacy
endpoints must be re-exported from independently verified source into
tenant-v1, then independently bound to the intended release. Do not silently
fall back to legacy reads. Commission all authorized storage nodes and
clients together; validate backup, replication and quotas on the physical
infrastructure before enabling any deployment. The new endpoint is not a
production authorization and does not prove immutable storage, distributed
quota atomicity, or concurrent same-tenant multi-node write convergence.

Prior checkpoint 1449a138: both hosted workflows passed
49064486299 / 49064486257. Four new regression methods exercise identical
bytes and ciphertext separation across tenants and peers, legacy collision
refusal, exact-quota idempotence, and real two-tenant Cortex export/restore.
Exact-head QA and independent review are required for this increment.
