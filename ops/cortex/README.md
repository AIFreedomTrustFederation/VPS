# Sovereign Cortex hosting — first slice (staging only)

Founder objective: replace mandatory R2/Pages storage and application hosting with the Federation-operated VPS network, keeping GitHub as canonical source, review, release identity and evidence. No paid service or new billing activation. This branch does not commission a host or change DNS.

## Reuse and boundaries

- Source: private AIFreedomTrustFederation/c-848263; existing artifact gateway PR #29 handles private engineering quarantine, not public deployments.
- Keep the existing accepted public build path and AIFT-Forge public-artifact preflight; never deploy the private intake archives or repository source to a public web root.
- Reuse VPS ops/network Kubo/libp2p and enrollment, the existing native site registry and rollback/evidence interfaces. The current lab has no public gateway, cross-host replication or tenant encryption acceptance. Do not expose its RPC or turn its private swarm into a public network.
- GitHub releases may carry bounded release artifacts and signed manifests; GitHub is not an unrestricted object store or an always-on VPS. CI can be hosted or isolated self-hosted, and must not run untrusted PRs with host credentials.

## Executable staging component

On an authorized Linux host with Python 3.10+, provide an immutable operator-owned copy of the accepted Cortex release-bundle (dist/, preflight.json, commit.txt). Independently authenticate the expected commit and SHA-256 of the preflight report through the release verification/approval chain. Do not derive trust from untrusted bundle contents alone. Use a private, pre-created staging directory, serialize invocations with the existing deployment lock, and keep the incoming bundle inaccessible to other writers. Run:

    python3 ops/cortex/stage.py /path/to/accepted/release-bundle /path/to/private/staging EXPECTED_COMMIT TRUSTED_PREFLIGHT_SHA256

The script verifies the preflight report digest and schema, exact commit marker, complete per-file inventory, path safety and size bounds; stages a separate candidate directory; rejects replacement of an existing candidate. It does not activate a route or grant a release. No source archive extraction or execution occurs here. Staged files are not automatically web-accessible. Tests: python3 -m unittest discover -s ops/cortex -p 'test_stage.py' -v.

## Origin integrity model (`serve.py`, `promote.py`)

- **Served bytes are the verified bytes.** At startup the origin reads every file once (directories opened with `O_NOFOLLOW` relative to their parent, files with `O_NOFOLLOW|O_NONBLOCK`), computes the unchanged root digest over exactly those bytes, and refuses to bind on any mismatch, symlink, FIFO/device, unreadable directory or bundle over `--max-bundle-bytes` (default 256 MiB, same as `cortex-bundle-digest.sh`). Requests are answered only from that in-memory snapshot. Files rewritten, added, deleted or swapped for symlinks after startup are never served; ETags are the real content hash.
- **Continuous detection.** A monitor re-scans the on-disk root every `--integrity-interval` seconds (default 30). Any divergence latches `/healthz` to HTTP 503, `ready: false`, `integrity.state: "tampered"`; restoring the files does not clear it. Recovery is a restart against a re-verified release. Between a mutation and the next scan, `/healthz` can still report ready, but the served bytes never change.
- **Write boundary.** `/healthz` reports `write_boundary.origin_can_modify`: true when the origin runs as root, owns any entry in the release (owners can always `chmod`), has write permission on any file or directory in it or on its parent, unless the filesystem is mounted read-only. `promote.py` and `--rollback` refuse a candidate that can modify its release (`origin_can_modify_release`) unless `--allow-origin-writable-root` is given; that opt-out exists for same-user fixtures and lab hosts and is recorded in the receipt's `health`.
- **Promotion binding.** Promotion and rollback accept a candidate only when `/healthz` is 200, `ready: true`, commit and digest equal the expected values, and `integrity` shows the verified memory snapshot with a matching disk digest.
- **Production deployment requirement (not yet demonstrated on a real host).** Release bundles must be owned by an artifact identity distinct from the origin's execution identity (for example `root:root`, directories 0755, files 0644) and served read-only (for example a read-only bind mount or systemd `ReadOnlyPaths=`), with the origin running unprivileged without write access to the bundle or its parent. `WriteBoundaryAcceptanceTest` exercises this with real kernel permission checks (release owned by root, origin and promotion running as `nobody`); it needs root and is not a physical-host acceptance.
- **Authenticated digest binding.** The broker now records the outer bundle, preflight and independently scanned served-root SHA-256 values in an authenticated stage receipt. The receipt is not production authority. A distinct enrolled promotion signer authorizes the exact subject; rollback uses a separate purpose and binds the currently active transition.

Tests: `python3 -B ops/cortex/test_serve.py -v` and `python3 -B ops/cortex/test_promote.py -v`; as root, `python3 -B ops/cortex/test_serve.py -v WriteBoundaryAcceptanceTest`.

## Protected promotion and rollback (candidate)

The existing promotion engine now requires an explicit mode. Use
`--fixture-mode` only for an isolated runtime beneath `/tmp`; the optional
writable-origin exception is fixture-only. Production refuses fixture opt-outs
and legacy, unaccepted active state. The production controller runs as root
from a root-managed installation outside any builder-writable directory. It
launches the origin as a dedicated non-root account with no supplemental groups,
no App credentials, and no receipt/signing keys in its environment.

Before commissioning, create distinct root-owned stage, origin, runtime and
promotion-reservation directories with no overlap. Stage/runtime/reservations
are mode 0700. The origin store is traversable by the dedicated origin account
but not writable by it; the controller installs verified releases as root
(directories 0555, files 0444). Keep credential files 0600 outside all public
or build-controlled storage. The broker's `--stage-receipt-key-file` must use a
distinct secret from the release authorization and webhook keys. Stage output
from a fixture is never accepted as production authority. No keys or tokens
belong in GitHub commits, arguments containing secret values, or logs.

Production requires these inputs to the existing `promote.py --production`
command, in addition to `--runtime`, `--app`, `--bundle`, `--expected-commit`
and `--expected-digest` for a forward promotion:

- `--stage-store`, `--origin-store`, `--promotion-state`, `--origin-user`;
- `--stage-receipt`, `--preflight`, `--stage-receipt-key-file`;
- `--aift-os-root`, `--app-key-file`, `--producer-keys`, `--verifier-keys`,
  `--promotion-keys`, `--promotion-authorization`.

The bundle path is the configured origin-store root followed by the exact
commit and preflight hash joined with a hyphen. The controller authenticates
the stage receipt, verifies the current enrolled roles and independent
Ed25519 authorization against fresh App-authenticated main, installs and
recomputes the origin digest, launches the candidate under the dedicated uid,
checks snapshot/read-only health, then verifies main and authorization again
before creating a durable one-attempt reservation and switching active.json.
The signed envelope uses the canonical JSON and domain defined in
`promotion_contract.py`. It binds repository, ref, source commit, bundle ID,
outer bundle hash, preflight hash, served-root hash, verifier envelope hash,
purpose, signer identity and a maximum five-minute lifetime. Use the existing
independently enrolled signing service; the controller has public signing
keys only. A failed/uncertain attempt requires operator reconciliation; never
delete the reservation to manufacture a retry. Before changing active.json,
the controller also persists an application-level pending-transition.json.
After the pointer and an immutable transition receipt are synced, and the
previous origin's pidfd confirms termination, it removes the pending hold.
An uncertain switch, incomplete receipt or unconfirmed drain blocks all later
production transitions for that app, including another commit. Reconcile the
actual active pointer, exact running origins and receipts under the promotion
lock before any separately authorized recovery. Do not clear the hold blindly.

For rollback, supply the previously accepted target's authenticated receipt,
preflight and a separately signed rollback authorization with the active
commit/root/transition identifier and current canonical main. Invoke the same
controller with `--rollback` and no `--bundle`. It verifies the prior accepted
subject recorded in active state and reserves the rollback against that exact
active transition. The state retains the former active release for recovery.
Do not reuse a forward-promotion signature for rollback.

Hosted acceptance exercises real Ed25519 signatures, actual staged files,
actual root-owned origin installation, real kernel UID separation, local HTTP,
state switching and rollback with synthetic GitHub App responses and enrolled
fixture registries. This is not a live App authentication or physical
production acceptance. The actual gateway must consume the protected state file
and verify the expected origin, remain separated from private staging/storage,
and preserve the existing Pages route until authorized end-to-end recovery is
proven. Do not enable a privileged GitHub branch runner or automatic production
routing based solely on these tests.

## Remaining physical commissioning and integration

1. GitHub release adapter: publish only independently approved public dist plus a digest-bound release descriptor; private build transport remains private. Pull exact accepted artifact on the VPS with narrowly scoped read-only access or existing signed Hermes transport. Validate archive paths before materializing the bundle. Preserve receipts independently of temporary Actions artifacts.
2. R2 replacement: add an authenticated object adapter to the existing network (not another daemon). Client-side encrypt confidential objects with an audited tool such as age and per-tenant keys before adding to Kubo. Record ciphertext CID and ciphertext SHA-256 in authorized metadata. Authenticate requests via existing identity/capability layer, enforce disk quota, retention and replay rules. No plaintext private archives in public IPFS, public discovery or public gateway. Pin approved public release objects separately. At least two enrolled storage hosts must independently pin and retrieve identical verified content; same-host testing is not production redundancy. Verify recovery, repair, revocation and key rotation.
3. Public hosting: extend existing native registry to serve complete static app bundles, not just an HTML file. Reuse existing site gateway or audited open-source HTTPS reverse proxy (e.g. Caddy); use an isolated origin for the Cortex SPA, verify client routes, asset MIME types, CSP and APIs, preserve auth/session boundaries. Do not enable arbitrary CID proxying. Public release route must not be able to access quarantine or private storage.
4. Deploy accepted exact-commit candidate with blue/green activation and rollback, record signed/versioned deployment receipts, exercise independent browser and API acceptance. Test through a separately authorized staging hostname before replacing existing mysterion.aifreedomtrust.com Pages deployment.
5. After healthy VPS operation, obtain scoped authorization for production routing, verify DNS/TLS and exact marker, preserve the Pages deployment as rollback until recovery acceptance. Website portal should continue linking to the stable Cortex hostname. Existing app source, page link and Pages deployment are unchanged by this slice.

No real host, Docker/Kubo peer, DNS or production acceptance is implied by fixture tests. Do not claim a complete R2 replacement until authenticated storage and distinct-host recovery have executed.
