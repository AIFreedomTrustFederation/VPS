# Sovereign server: V22 Android commissioning and recovery

This is the local Android/Termux profile of VPS, not evidence of an independently hosted Linux VPS. The operator's December 4, 2026 commissioning evidence was reported in [Federation issue #82](https://github.com/AIFreedomTrustFederation/www.aifreedomtrust.com/issues/82#issuecomment-7415250679). The subsequent operator output demonstrated startup of a restored, paused worker on a separate loopback port and recovery of its prior job and receipt chain; the original worker, dashboard and backup were preserved.

## Demonstrated scope

- Dashboard source: VPS `ebc2ff6654a8c9c662bb40aafb264bc622b12ff2`; native Next.js production build, loopback port 3000, detached supervisor and 12 authentication checks.
- Worker source: AIFT-OS `9404b94421bed0de080f5cb800fd4fe05e86124d`; App 5861093, loopback 18787, one read-only VPS audit, locally accepted receipt, no signed completion credit, paused queue.
- Native site: `aift-sovereign-cloud`, HTTP 200; artifact SHA-256 `65f920c350122dbbcb04253ee323e2ccb6c43e303762b5f2a7efe0a91f1618e9`.
- Local snapshot: 20 manifest members, one engineering job, one receipt; isolated file/SQLite/receipt-chain verification and restored daemon startup passed.
- Managed Aetherion launch deferred by the existing memory admission gate. The model's recorded integrity passed; no managed inference acceptance is claimed.

These are operator-reported device observations, not new CI results or current live availability. The original commissioning scripts were run on the operator's device and have not yet been incorporated into this repository.

## Verify a completed local snapshot

Requires Python 3.11+ (stdlib only). On the host with a completed V22 backup, run:

```sh
python3 -B scripts/aift-verify-backup.py /absolute/path/to/completed/backup
```

Pass the snapshot directory containing SHA256.json, jobs.sqlite3, native-registry/sites.json and its manifest-listed members. Do not point this tool at a live database or a changing directory. It verifies manifest hashes, rejects unexpected files, unsafe relative names and symlinks, rejects SQLite sidecars, opens the copied SQLite database read-only/immutable, checks integrity, and counts jobs and receipts. It does not restore files, authenticate the manifest, validate the receipt chain, decrypt or export data, or access network services. The snapshot's acceptance.json is informational and outside the original manifest. Use AIFT-OS's canonical Ledger.verify_chain on a separate restored copy for receipt verification.

The verifier is a first reusable component, not the full installer. It assumes an owner-controlled, quiescent backup directory; it is not an adversarial concurrent-filesystem sandbox. An unsigned checksum manifest alone cannot establish provenance or prevent a party from replacing both data and checksums.

## Remaining integration and gates

1. Recover and review the exact local commissioning scripts before packaging. Remove hardcoded release paths and machine-specific timestamps; introduce explicit profiles, pinned source and reusable start/stop/status controls. Do not copy credentials or runtime state into Git.
2. Consolidate native Android and independently hosted Linux service profiles. Preserve AIFT-OS queue ownership, receipt validation, credential boundaries and AIFT-Runtime resource admission.
3. Add restart and boot recovery, resource budgets, liveness-aware registration and verified update/rollback. Detached startup alone is not proof of automatic restart or boot survival.
4. Add encrypted off-device backup and a full dashboard-plus-worker disaster recovery test; the current snapshot is local and unencrypted.
5. Audit native site server actions, private reads, mutation authorization, registry concurrency and hosted HTML origin isolation before enabling any remote access. Do not publish the existing worker console (its read endpoints are not authenticated). Do not enable Cloudflare, change DNS, enroll credentials or deploy from this draft.

See [AGENTS.md](../AGENTS.md), [validation.md](validation.md) and [aetherion-node-host.md](aetherion-node-host.md) for existing ownership, validation and resource policies. This work complements VPS #52 (remote deployment acceptance) and #22 (Aetherion profile); it does not supersede or integrate those branches.
