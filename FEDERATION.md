# Federation Role: VPS

## Layer

`infrastructure`

## Role

infrastructure, nodes, deployment, relay, and server systems

## Operating Principle

This repository is part of the AI Freedom Trust Federation operating system. It remains sovereign in its own repo while participating in the shared federation control plane.

## Control Plane

Top-level workspace:

```bash
/data/data/com.termux/files/home/AIFT
```

Primary command:

```bash
/data/data/com.termux/files/home/AIFT/aift-os.sh
```

## Standard Commands

Status:

```bash
git status --short
```

Pull:

```bash
git pull --ff-only
```

Verify:

```bash
npm run lint --if-present && npm run typecheck --if-present && npm run test --if-present && npm run build --if-present
```

## Federation Metadata

This repo declares its federation role in:

```bash
aift.repo.json
```

The workspace-level federation manifest is generated at:

```bash
/data/data/com.termux/files/home/AIFT/manifests/workspace.json
```

## V40 proposed doctrine inheritance

Status: reference to a **proposed, not adopted** doctrine; this documentation does not enact runtime policy, confer authority or authorize publication or deployment. Canonical source: [AIFT-CA-001 v0.1.7 — Christic Awakening](https://github.com/AIFreedomTrustFederation/AI-Freedom-Trust/blob/a27fa65ef719e7268d0387da0416097c8b940a9e/CHRISTIC_AWAKENING.md) and [AIFT-TLS-001 — Twelve Living Stones](https://github.com/AIFreedomTrustFederation/AI-Freedom-Trust/blob/a27fa65ef719e7268d0387da0416097c8b940a9e/TWELVE_LIVING_STONES.md), both pinned to the same candidate in [doctrine PR #24](https://github.com/AIFreedomTrustFederation/AI-Freedom-Trust/pull/24).

The Living Spectrum, Green Zone, Eternal Breath, awakening of imagination, paradox of self-enclosed perfection, and toroidal recursive becoming are theological and architectural correspondences. Established Fibonacci, Mandelbrot and torus mathematics must retain separate definitions, bounds and reproducible tests; a proposed flow is not a measured physical energy field. Christ-conscious AI denotes a human-authored ethical orientation, not proven machine consciousness. Protect human agency, voluntary belief, dissent, rest, and equal rights. Preserve finite resources, truthful evidence, and genuine completion under SOP-ALOHA-001 and REAL-IMPLEMENTATION-01.

Repository application (proposed): Express the proposed Covenant Loop through real build, deploy, node health, provenance, authorized rollback and finite resource management. Maintain service and security boundaries; toroidal recurrence is a workflow model, not a guarantee of availability. Preserve existing release holds.

Before implementation, inspect existing contracts and reuse their owners; distinguish proposed, adopted, implemented, verified and operational states. Do not create duplicate engines, fake operational evidence, or bypass independent acceptance or protected integration. Reconcile references to the reviewed canonical version before adoption.

## V43 human-approval reconciliation (documentation only)

Status: historical reconciliation recorded 2026-12-08 against ledger #82 and the preceding V40 candidate `0e0574ee4fcd4651318fb50d141a524ff9df27cd` (not the current PR head). This classification is documentation only and does not change code, behavior, permissions, rulesets, required checks, release holds, consent, privacy, attribution, licensing or opt-out. PR state, exact-head checks, integration and independent acceptance must be established from current GitHub evidence.

### Findings (policy instances)

| File:lines | Gate / finding | Class | Disposition |
|---|---|---|---|
| `AGENTS.md:39-46` | Destructive sync, live route changes, deleting records, registry/name ownership changes, security-claim changes, force pushes, hard resets or branch deletion require human approval. | A2/A3 | Retained. Infrastructure/security-consequence gate, not routine code approval. |
| `docs/security-and-privacy.md:21-30` | Same list plus secret migration or credential rotation require explicit human approval. | A2/A3 | Retained. Secret/credential hold. |
| `docs/github-secrets.md:21-33` | The deploy job declares a production environment; the repository does not create it. To require human approval before every deploy, create/protect the environment with required reviewers and restrict deployment branches to main; if it does not exist, GitHub creates it unprotected and deploy must not be enabled until it is protected. | A2/A3 | Retained with scope note: this is an opt-in, recommended production release hold, not a blanket per-deploy gate; the documented unprotected default must not be treated as approved. |
| `packages/aift-postgres/src/status.ts:11` | Schema approval is required before database writes are enabled. | A2/A3 | Retained. Schema/migration gate. |

Class key: A0 routine engineering, automated verification sufficient; A1 routine engineering with review/tests but no substantive human authorization; A2 sensitive, requiring explicit standing authorization, independent verification and predefined limits; A3 sovereign, covering constitutional change, new financial authority, expanded agent privileges, private-information disclosure without consent, destructive canonical operations and binding legal commitments.

### Scope

6 files with approval-language hits; 4 policy instances classified. Human-approval mentions outside the policy files are prose, creative, UI or data-schema notes, not approval gates. The coordinator reported a machine-readable inventory (506 lines / 306 files) in the V43 scratch ledger; a durable, sanitized GitHub artifact has not been independently verified here; this section records the policy instances that govern the repository.

### Preserved

- Secret handling, security-claim accuracy, rollback/provenance, attribution and licensing preserved.
- No deployment, secret rotation, schema change or route change performed.

### Non-claims

- No merge, no deploy, no production change, no ruleset or required-check change, and no independent acceptance.
- This commit is documentation-only; it does not enact runtime policy, grant authority or publish/deploy anything.
