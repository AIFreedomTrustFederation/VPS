# Federation Network — lightweight Compose lab (V47 first slice)

This standalone, opt-in Linux Docker Compose module is a real Kubo/libp2p/CID storage foundation for Hermes. It does not start mail, inference, a second scheduler or a second identity database. No host ports, public swarm, paid API, registry at runtime or external service is required after a verified image is locally available. Docker access is privileged: operators run it; never mount the Docker socket into Hermes or a workload.

## Scope and upstream
- Kubo (https://github.com/ipfs/kubo), candidate compatibility target 0.43.1, image `ipfs/kubo`; official Docker guidance https://docs.ipfs.tech/install/run-ipfs-inside-docker/. Confirm exact platform digest, release license (including transitive licenses), provenance and security before use; no digest was guessed. Kubo includes libp2p and IPFS storage; do not add a second daemon or Boxo service.
- Internal Docker bridge plus private swarm key; RPC loopback inside each container, gateway disabled, public bootstrap and routing disabled. Shared key is coarse membership, NOT tenant ACL, revocation, individual FIAM enrollment or encryption at rest. Only disposable nonsensitive data until client-side encryption and authorization exist.
- Memory default 384 MiB and 0.75 CPU per node; storage target 128 MB is a Kubo setting, NOT a hard disk quota. Use a dedicated bounded filesystem and monitor free space. No restart loop by default.
- Compose requires a Linux Docker host with Compose v2, not ordinary unprivileged Termux. For a phone, use the native Termux node in [`termux/`](termux/README.md): same private swarm rules, no containers, and it leaves the phone's mail and inference services alone.

## First start (authorized spare Linux machine)
From this directory, as an authorized non-root Docker operator. Verify Docker is local, the selected image digest resolves to the reviewed Kubo 0.43.1 release for the host, and disk/memory headroom is sufficient. Import/pull that exact digest explicitly once, or load a verified offline image. Do not use latest.

```sh
export AIFT_KUBO_IMAGE_DIGEST=sha256:REPLACE_WITH_VERIFIED_DIGEST
export AIFT_NETWORK_ROOT="$HOME/.aift-network-lab"
export AIFT_NETWORK_UID="$(id -u)" AIFT_NETWORK_GID="$(id -g)"
python3 prepare.py "$AIFT_NETWORK_ROOT"
docker compose --profile lab -f compose.yml config --quiet
docker compose --profile lab -f compose.yml up -d --pull never --wait
docker compose --profile lab -f compose.yml exec -T node-a ipfs swarm peers
docker compose --profile lab -f compose.yml ps
```

`node-b` is in the `lab` profile. The commands above use `--profile lab` for the two-peer lab. For a single-node `node-a` deployment, omit `--profile lab`; the smoke script always passes it.

No host port is exposed; use local CLI via docker compose exec. Never commit state, config, swarm.key or identity material. Keep state outside Git; do not point this module at existing IPFS data. Do not run as root. The key is generated once on the host, persisted mode 0600, never printed. If it differs on restart, the node refuses to start. Back up keys through existing authorized encrypted mechanisms.

## Real same-host smoke
```sh
bash smoke.sh
```
Uses a unique Compose project and temporary state, two distinct real Kubo peers, direct private connect, CID add, actual transfer and remote pin, then retrieval after either container stops. Cleans only its own disposable project. It does not prove cross-host failover, automated replication, encrypted-at-rest storage, malicious peer rejection or production acceptance. No secrets in test payload. Do not run against a remote Docker context.

## Stop / rollback
```sh
docker compose --profile lab -f compose.yml down
```
Retains bind-mounted state. Do not delete data or keys unless independently backed up and authorized. Restore previous configuration/image via existing protected workflow; do not overwrite an initialized repository.

## Hermes continuation — no competing infrastructure
1. Run static gate and actual smoke on an eligible host with pinned image. Record actual exact SHA, platform digest, outcomes and limits on #82. Verify wrong-key isolation before expanding exposure.
2. Select native Go/libp2p or Kubo packaging for Termux after measuring footprint; no container requirement on Android. Integrate existing VPS enrollment and AIFT-OS signed worker protocol, individual revocation, signed config, approved peer addresses and bounded discovery. Physical P1 requires two authorized machines, not this lab.
3. Add encrypted per-tenant object API, authenticated CID manifests, quota enforcement, replication/repair, independent challenges and restore. No private workloads or data until validated.
4. Extend existing Hermes job and lease interface; do not create new queue or grant Docker access. Reuse existing Aetherion module/native runtime, Mox relay, FIAM, MoBox, Forge and Booksmith adapters. Restic backup and offline image bundles are follow-ups after license/digest selection and restore validation.
5. No paid services or new expenditure. No public exposure, deployment or new PR authorized by this commit. Preserve existing branch protections and release holds.

Canonical design: [V46 architecture](../../docs/federation-network-architecture.md). Ledger: https://github.com/AIFreedomTrustFederation/www.aifreedomtrust.com/issues/82.
