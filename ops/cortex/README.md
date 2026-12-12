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

## Remaining integration (not implemented here)

1. GitHub release adapter: publish only independently approved public dist plus a digest-bound release descriptor; private build transport remains private. Pull exact accepted artifact on the VPS with narrowly scoped read-only access or existing signed Hermes transport. Validate archive paths before materializing the bundle. Preserve receipts independently of temporary Actions artifacts.
2. R2 replacement: add an authenticated object adapter to the existing network (not another daemon). Client-side encrypt confidential objects with an audited tool such as age and per-tenant keys before adding to Kubo. Record ciphertext CID and ciphertext SHA-256 in authorized metadata. Authenticate requests via existing identity/capability layer, enforce disk quota, retention and replay rules. No plaintext private archives in public IPFS, public discovery or public gateway. Pin approved public release objects separately. At least two enrolled storage hosts must independently pin and retrieve identical verified content; same-host testing is not production redundancy. Verify recovery, repair, revocation and key rotation.
3. Public hosting: extend existing native registry to serve complete static app bundles, not just an HTML file. Reuse existing site gateway or audited open-source HTTPS reverse proxy (e.g. Caddy); use an isolated origin for the Cortex SPA, verify client routes, asset MIME types, CSP and APIs, preserve auth/session boundaries. Do not enable arbitrary CID proxying. Public release route must not be able to access quarantine or private storage.
4. Deploy accepted exact-commit candidate with blue/green activation and rollback, record signed/versioned deployment receipts, exercise independent browser and API acceptance. Test through a separately authorized staging hostname before replacing existing mysterion.aifreedomtrust.com Pages deployment.
5. After healthy VPS operation, obtain scoped authorization for production routing, verify DNS/TLS and exact marker, preserve the Pages deployment as rollback until recovery acceptance. Website portal should continue linking to the stable Cortex hostname. Existing app source, page link and Pages deployment are unchanged by this slice.

No real host, Docker/Kubo peer, DNS or production acceptance is implied by fixture tests. Do not claim a complete R2 replacement until authenticated storage and distinct-host recovery have executed.
