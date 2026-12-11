# Integration ledger — VPS

## 2026-12-11 — Kubo v0.43.2 pin, 0600 private metadata, test master seam

- Branch: `fix/vps-kubo-0432-perms-test-seam`; code evidence commit `4f9523578dd8c2a713625448a51208dabf0dd05a`.
- Base: `dd9a00d80cd8cd0497305d13e613500d6b5495ee` (PR #72 merge).
- Change: pin Kubo v0.43.2 by OCI index digest `sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b`; make `atomic_write` create/replace private metadata owner-only (0600); remove the unused test master seam; add `test_private_metadata_permissions`; point the Compose profile test at rebuild `6283f63`/`422fae37` and the pinned image; update `ops/federation-cloud.md`.
- Evidence: Kubo v0.43.2 binary SHA256 `1cdd3f5b915bdef2682aae49a14a15ee042c758d57b4d291758f269888c37941` from the release tarball whose SHA512 verified; object storage 14/14 (including per-node key isolation, private-metadata 0600, native Kubo read-through); full acceptance 49/49 with rebuild `6283f63`/`422fae37` and Kubo 0.43.2; Compose 1/1; network Compose lab profile config OK; browser desktop/mobile/library 10,136/277 chars, marker 6283f63, 0 console errors/page errors/CSP violations/failed requests/external resources (18/9 subresources).
- Hosted CI: no run for the branch. `aift-local-qa` and `federation-evidence` trigger on push to main/pull_request only and do not declare `workflow_dispatch`; there is no ops-acceptance branch workflow. No PR was opened per the standing rule. The local suite is source verification, not hosted CI; hosted CI is a precise blocker.
- Merge/production: not merged/deployed. Host DNS/SSH blocker; Pages recovery preserved; PR #30 not merged.
- Non-claims: not hosted, production deployed, independently accepted, or physically verified. This ledger commit is docs-only; the code evidence commit is 4f952357.