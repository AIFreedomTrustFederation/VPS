# Integration ledger — VPS

## 2026-12-11 — Kubo v0.43.2 pin, 0600 private metadata, test master seam

- Branch: `fix/vps-kubo-0432-perms-test-seam`; code evidence commit `4f9523578dd8c2a713625448a51208dabf0dd05a`.
- Base: `dd9a00d80cd8cd0497305d13e613500d6b5495ee` (PR #72 merge).
- Change: pin Kubo v0.43.2 by OCI index digest `sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b`; make `atomic_write` create/replace private metadata owner-only (0600); remove the unused test master seam; add `test_private_metadata_permissions`; point the Compose profile test at rebuild `6283f63`/`422fae37` and the pinned image; update `ops/federation-cloud.md`.
- Evidence: Kubo v0.43.2 binary SHA256 `1cdd3f5b915bdef2682aae49a14a15ee042c758d57b4d291758f269888c37941` from the release tarball whose SHA512 verified; object storage 14/14 (including per-node key isolation, private-metadata 0600, native Kubo read-through); full acceptance 49/49 with rebuild `6283f63`/`422fae37` and Kubo 0.43.2; Compose 1/1; network Compose lab profile config OK; browser desktop/mobile/library 10,136/277 chars, marker 6283f63, 0 console errors/page errors/CSP violations/failed requests/external resources (18/9 subresources).
- Hosted CI: no run for the branch. `aift-local-qa` and `federation-evidence` trigger on push to main/pull_request only and do not declare `workflow_dispatch`; there is no ops-acceptance branch workflow. No PR was opened per the standing rule. The local suite is source verification, not hosted CI; hosted CI is a precise blocker.
- Merge/production: not merged/deployed. Host DNS/SSH blocker; Pages recovery preserved; PR #30 not merged.
- Non-claims: not hosted, production deployed, independently accepted, or physically verified. This ledger commit is docs-only; the code evidence commit is 4f952357.

## 2026-12-12 — Studio AI V71 artifact gateway V1.1 ingestion (c-848263 PR #29)

- Source: c-848263 PR #29, merged 2026-12-11T16:04:08Z, merge commit `e4beda1bd3e1981bd5eadb1c2213765d6b1e0938`, head `ea40422cd3f173a20d2d3087deff229f40f99d2e` (branch `feat/federation-artifact-gateway-v1`).
- Files: `.github/workflows/intake-fixture.yml` (new), `.github/workflows/private-cortex-intake.yml` (modified), `docs/federation-artifact-intake.md` (new), `scripts/federation_artifact_intake.py` (new, 344 lines), `tests/test_federation_artifact_intake.py` (new, 155 lines).
- What it is: bounded private quarantine/replay-protection intake for private draft-release packages; manifest binding, SHA-256, archive limits, traversal protection, heuristic secret scan, quarantine (no extraction), machine-readable receipts; transport only; not a build, deploy, merge, or execution path.
- VPS integration: `ops/federation-cloud.md` line 12 references the c-848263 script as the private quarantine boundary; VPS `ops/artifacts/ingest.py` remains the separate verified-release→storage→receipt path.
- Verification: local `python3 -m unittest tests.test_federation_artifact_intake` at `e4beda1b`: 21/21 OK. Hosted PR #29 checks: fixture fail, gitleaks fail, verify fail, intake/publish skipping (runs 48820404194, 48820404475, 48820390873, 48820404209); re-run 49012650528 also failed. Cause established: c-848263 `ci.yml`/`secret-scan.yml` pin `actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803`, which returns 422 No commit found in this repo, so verify/gitleaks fail before scanning; the fixture gate uses valid `checkout@v4`; re-run after updating the pin; do not treat as accepted.
- Non-claims: no production deployment, R2 activation, Studio AI source reconstruction, or production-ready claim; no hosted acceptance; the gateway is transport/quarantine only.
- Next: update the stale checkout pin `d23441a48e516b6c34aea4fa41551a30e30af803` in c-848263 `ci.yml`/`secret-scan.yml` (and `cloudflare-pages-release.yml`) to a valid commit/action; re-run; no production promotion until then. This ledger commit is docs-only; the c-848263 merge commit is `e4beda1b`.