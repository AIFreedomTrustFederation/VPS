# AIFT Federation Network — V46 sovereign distributed infrastructure

Status: founder-directed engineering architecture; **not** production acceptance. Issued 2026-12-08. Canonical coordination: [ledger #82](https://github.com/AIFreedomTrustFederation/www.aifreedomtrust.com/issues/82). Primary implementation: VPS; canonical integration branch main. SOP-ALOHA-001, V45, existing release holds and authorization policies remain binding. Federation Automation App 5861093. Mysterion coordinates, Hermes executes, Claude handles UXI/documentation, Grok handles infrastructure, ChatGPT reconciles architecture and verifies work it did not implement, Aetherion assists locally when actually enabled.

## 1. Mission and principles

Build an open, portable, decentralized, Federation-operated network of voluntarily enrolled phones, desktops, servers and edge devices providing communications, storage, compute, AI, application hosting, knowledge preservation and software distribution. No single device or provider should be irreplaceable; do not claim that this is already true. Keep humans in control of identity, data, resources and consent. The whole exists in every part as structure, not surveillance. The network is a self-healing computational architecture, not a claim of biological life, consciousness or spiritual authority. Preserve dissent, independent rejection and revocation. Extend existing code; do not create competing identity, orchestration, ledger or control planes.

## 2. Evidence baseline and reuse inventory

2026-12-08 PT: founder-supplied physical Termux transcript at VPS commit [619dcb42](https://github.com/AIFreedomTrustFederation/VPS/commit/619dcb42dc6f0e4eb5041011f8e29978b293b150) shows bootstrap 6/6 and loopback end-to-end 14/14. Native PIE Mox v0.0.17 and HMAC relay ran on loopback; signed request reached actual local mailbox; invalid signatures, forbidden links, replay, stale timestamps and kill switch were tested; privacy checks passed. Gateway invocation was a test harness, not live public delivery. Android background-process limit was raised; reboot recovery not proven. Node 001 is DEV/TEST ONLY. Residential SMTP restrictions and reverse DNS limitations are reported, not independently tested. No public mail, live mesh or production claim. Authenticated GitHub branch read confirms subsequent [607516c6](https://github.com/AIFreedomTrustFederation/VPS/commit/607516c6269c63c20b358f2474f96e0840fd7e7f) (dialog/port fixes); not physically tested in this session. Do not publish device identifiers, IP addresses, secrets or private topology.

Repository inventory: 24 repositories returned by authenticated search; 23 tree inventories readable, one historical snapshot archive tree unavailable through the connector. Tree/file presence is not runtime acceptance. Relevant reuse:
 
| Owner | Existing evidence | Next integration / limit |
|---|---|---|
| VPS | [node enrollment](https://github.com/AIFreedomTrustFederation/VPS/blob/main/docs/node-enrollment-standard.md), [node profile script](https://github.com/AIFreedomTrustFederation/VPS/blob/main/scripts/aift-node-identity.mjs), app foundry/agent; mail branch | Profile is metadata, not cryptographic node identity; reuse enrollment, restrict diagnostic output; signed mesh, supervision and physical failover unverified |
| AIFT-OS | [remote protocol](https://github.com/AIFreedomTrustFederation/AIFT-OS/blob/main/federation_automation/remote_protocol.py), [remote worker](https://github.com/AIFreedomTrustFederation/AIFT-OS/blob/main/federation_automation/remote_worker.py), scheduler, receipts and continuity | Ed25519 method/path/timestamp/nonce/body signing and allowlisted source_verify worker exist in source; reuse, not arbitrary remote code; actual cross-host operations and quorum unverified |
| AIFT-Runtime | [identity and scoped memory](https://github.com/AIFreedomTrustFederation/AIFT-Runtime/blob/main/runtime/bootstrap/aetherion_bootstrap/identity.py), OS automation gateway tests | Preserve consent and journal isolation; remote inference routing, resource and failover tests required |
| AIFT-Forge | [mission scheduler](https://github.com/AIFreedomTrustFederation/AIFT-Forge/blob/main/packages/forge-core/src/scheduler/engine.mjs) | Local mission scheduler is not distributed scheduling; consume existing Hermes interfaces, never infer elevated approval from local mission state |
| AI-Freedom-Trust | [sovereign network flight paper](https://github.com/AIFreedomTrustFederation/AI-Freedom-Trust/blob/main/docs/aetherion-flight-paper-post-quantum-sovereign-network.md) | Research/vision, not proof; align crypto agility and preserve governance |
| BookSmith-Federation-OS | [storage adapter manifest](https://github.com/AIFreedomTrustFederation/BookSmith-Federation-OS/blob/main/packages/storage-core/src/index.ts) | Federation-node adapter explicitly planned; no distributed persistence claim |
| booksmith-ai | [federated library architecture](https://github.com/AIFreedomTrustFederation/booksmith-ai/blob/main/docs/federated-library-architecture.md) | Private manuscripts and exports need tenant-scoped encrypted storage, consent and restore tests |
| MoBox | Android/Termux Wine/Box64 upstream foundation | Preserve upstream and licensing; add optional management interface, no blanket device control |
| Portal / FIAM | existing gateway and [recovery-key PR #95](https://github.com/AIFreedomTrustFederation/www.aifreedomtrust.com/pull/95) | Reuse human identity, verification mail and gateway; no public DNS or authentication changes in this document |
| DreamWeaver | existing internal client charter and open implementation-plan PR | Authorized world state, assets and session services; no live multiplayer claim |
| .github / Genesis | CI policy, identity schema and templates | Reuse shared catalog, evidence and enrollment contracts; no alternate governance |
| Aether Coin / Biozoe | storage-related source paths and active security proposals | Audit implementations before reuse; no token, payments or monetary commitments |
| Other repositories | inventory includes application, research, upstream and unrelated business projects | No forced integrations; preserve forks, historical archives and privacy |

Existing open work includes VPS #56 (commissioning/backups), #67 (doctrine proposal), AIFT-OS #221/#223 (evidence/policy), Runtime #38/#40 (native chat/reliability), BookSmith-Federation-OS #27 (local publishing), portal #95 (FIAM), and existing DreamWeaver plan. Recheck exact heads and applicable CI before implementation; these are not acceptance decisions. No percent-complete estimate without acceptance denominators.

## 3. Target architecture

```mermaid
flowchart TD
 H[Human and device owner] --> I[Existing FIAM and scoped enrollment]
 I --> N[Portable node runtime]
 G[GitHub canonical GitOps] --> S[Signed versioned manifests]
 S --> N
 N <--> P[Private encrypted peer fabric]
 P <--> O[Encrypted CID storage]
 P <--> C[Hermes compute and existing scheduler]
 P <--> M[Mox and signed mail relay]
 P <--> A[Aetherion inference and application services]
 O --> R[Verified backups and repair]
 C --> E[Independent receipts and ledger]
 M --> E
 A --> E
```

Trust boundaries: human identity separate from device, workload, agent and release signing keys; private mesh separate from public edge; tenant data separate from operational metadata; build and execution separate from independent verification. The control plane may deny writes during partition; no split brain. GitHub remains canonical while independently verifiable mirrors supply last valid signed configuration during outages.

### 3.1 Universal node
Extend VPS and AIFT-OS rather than duplicate. Linux ARM64/AMD64 and Termux first; Windows/macOS/embedded later after real tests. Device-generated cryptographic identity, owner-authorized enrollment, signed capability manifest, health, supervision, update, drain, repair, revoke, uninstall. Reuse existing CLI where possible. Candidate commands aift-node init/enroll/status/peers/capabilities/services/storage/verify/update/drain/repair/revoke/uninstall. Machine-readable status, exit codes, negative tests, no secrets in logs. Roles: edge, storage, compute, inference, relay, gateway, mail, validator, archive, build, coordinator, recovery. Roles are permission and capability gated, not inferred from hardware. Lifecycle UNENROLLED -> ENROLLED -> VALIDATING -> AVAILABLE -> ACTIVE -> DEGRADED/DRAINING -> RECOVERING; quarantine/revoke independently. Android not equivalent to hardened Linux; no default system-wide phantom-process bypass, preserve unrelated services and port allocations.

### 3.2 Identity and private fabric
Reuse FIAM for humans (OIDC/OAuth, WebAuthn/passkeys); separate enrolled device/workload credentials (evaluate SPIFFE/SPIRE), scoped capability grants, mTLS or authenticated peer sessions, short-lived grants, rotation, revocation, replay defense, secure recovery and hardware-backed keys where available. Keys stay local by default; authorized encrypted recovery only. Enrollment requires a trusted grant, not self-asserted peer ID. Crypto agility: inventory classical and PQ algorithms; evaluate reviewed ML-KEM/ML-DSA and hybrid key establishment, benchmark constrained hosts; no custom crypto or claim of full quantum security.

| Building block | Trade-off / recommendation |
|---|---|
| [go-libp2p](https://github.com/libp2p/go-libp2p) | Prefer initial application-level peer streams on unprivileged hosts; authenticated keys, allowlisted discovery, QUIC/TCP and relay/NAT options; measure mobile costs, private rendezvous, no public DHT by default |
| [WireGuard](https://www.wireguard.com/) / [wireguard-go](https://github.com/WireGuard/wireguard-go) | Optional full-IP overlay on authorized hosts, requires routing/TUN or OS VPN support and separate enrollment/discovery; not mandatory for Termux |
| [IPFS](https://docs.ipfs.tech/) / [IPLD](https://ipld.io/) / [multiformats](https://multiformats.io/) | Reuse CID and DAG standards; content addressing is neither access control nor guaranteed persistence; evaluate private block exchange, not public swarm for confidential data |
| [IPFS Cluster](https://github.com/ipfs-cluster/ipfs-cluster) | Candidate pin coordination on capable servers; overhead and trust model need validation; not a substitute for authorization or encrypted storage |
| [Filecoin](https://docs.filecoin.io/) | Research proof of replication and spacetime after basic storage works; challenge-response alone is not equivalent; no token required |

Evaluate maintained releases, license, exact pin, vulnerability status, interoperability, resource impact and replacement strategy before importing. No unrestricted proxy/exit or public relay. Private peer discovery, authenticated direct connections, bounded relays, NAT/CGNAT support, IPv4/IPv6, local operation and store-and-forward; remote reachability conditional on real network.

### 3.3 Storage and knowledge
Encrypt per tenant before chunking/distribution, authenticated encryption with managed keys and opaque manifests; CIDs over ciphertext where privacy requires, avoid equality leaks and public discovery. Chunked integrity, replication >=2 on distinct eligible holders, resumable retrieval, repair, quotas, retention, erasure coding when measured useful, restore and export. Deals are nonfinancial records of object, holder, redundancy/failure domains, duration, checks, repair and deletion. Random challenges, independent verification, distinguish possession from formal retrievability/replication/spacetime. Deletion includes cryptographic key revocation where appropriate and verified deletion requests; never promise instant erasure of offline replicas. Preserve authorized public research/source/releases and member-approved knowledge with provenance, licensing and versioning; no private manuscript, personal data or AI training by default.

### 3.4 Compute, AI and agents
Extend AIFT-OS Hermes worker/controller, durable queue, exact signed job manifests, allowlisted operations, expiring leases, fencing, heartbeats, idempotency, finite retries, cancellation, evidence and independent acceptance. Job inputs/artifact digests, scoped network permission, time/cost/resource ceilings, outputs and retry policy. Use rootless OCI or WASI sandbox where appropriate; no arbitrary remote execution on phones. Agent access must be real and authenticated. Aetherion local/remote inference: model digest, hardware-aware routing, verified downloads/cache, streaming, Stop, offline operation, request isolation, provenance; benchmark splitting models before adopting it. No private training data without consent. Forge handles build work via existing execution contracts. Preserve scoped memory. No uncontrolled agent spawning or new orchestration engine.

### 3.5 Services and applications
Desired service manifest: name/version/digest, eligible roles, replicas, health checks, data classification, dependencies, network exposure, trust/failure domains, CPU/memory/storage/battery/network limits, RTO/RPO, rollback and authorization. Stateless failover first; stateful service writes require proper fencing/quorum. Two nodes demonstrate redundancy, not surviving majority consensus. Three independent voting participants can tolerate one loss when configured correctly; losing quorum fails closed. No claim of exact-once external side effects. Mox + relay first, existing HMAC and replay controls; production egress requires authorized static/routable IP, provider port 25 policy, PTR, TLS, SPF/DKIM/DMARC, queues, bounces/suppression, caps, kill switch, restore and real external delivery with consent. Gateway then FIAM verification/recovery notifications. Shared identity, encrypted object API, inference and scheduling for Booksmith, DreamWeaver, MoBox and future apps. Private manuscript storage and multiplayer state require tenant/room isolation, explicit data permissions and independently tested recovery. No changes to public routes here.

### 3.6 Software and internet continuity
Signed releases/config with expiry and anti-rollback; TUF/in-toto/Sigstore/SLSA evaluation, SBOM, exact digests, reproducible builds, canaries and recovery artifacts. Independent Git mirrors, offline signed bundles, artifact mirrors, portable CI, DNS/gateway backup; GitHub is still canonical. Nodes may run last valid config subject to expiry/revocation. Eventually investigate business connectivity, IPv6, ARIN eligibility, ASN/IP resources, BGP, RPKI, redundant upstreams, reverse DNS and abuse response; ownership alone does not fix SMTP reputation or availability. No purchase, ASN/IP registration, colocation, public routing or financial commitments without A3. Nonfinancial resource metering only; tokens, rewards and payment systems require separate founder/legal/security approval.

## 4. Threat model and controls

| Threat | Required mitigation and evidence |
|---|---|
| Rogue or stolen node, Sybil/eclipsing | Enrollment allowlist, key binding, revocation, peer diversity, rate limits, quarantine; reject unknown/revoked peers |
| MITM, replay, forged config | Authenticated encrypted transport, nonce/expiry, signatures, version/fencing, pinned trust roots; tampering and stale negative tests |
| Supply chain, malicious updates | Signed artifacts, digest verification, SBOM, staged updates, safe rollback, independent checks |
| Data exfiltration / tenant leakage / CID correlation | Client encryption, scoped ACL, private discovery, redacted logs, metadata minimization, isolation tests |
| False storage claims / corruption | Independent randomized challenges, verified retrieval, repair, explicit degraded redundancy |
| Hostile jobs / agent prompt injection | Signed scoped manifests, sandbox, no untrusted data as instructions, allowlist, egress restrictions, finite budgets and explicit approval |
| Network partition / conflicting leaders | Quorum, fencing, idempotency, read-only degradation; demonstrate partition recovery |
| DoS / disk / battery / thermal exhaustion | Quotas, backpressure, circuit breakers, minimum free-space reserve, mobile thermal policy |
| Rogue operator / privilege escalation | Separation of duties, scoped revocable grants, audit receipts and independent acceptance |
| Physical failure / vendor outage | Separate failure domains, encrypted backups, verified restore and signed offline configuration |

Never commit credentials, private topology, recovery codes, verification links, private data or home IP/device identifiers. Sanitize public ledger records; use authorized encrypted evidence store for sensitive material. Every outward-facing service has kill switch, rollback, exposure and abuse limits.

## 5. Roadmap and acceptance gates

| Phase | Scope | Mandatory acceptance (not yet passed unless separately evidenced) |
|---|---|---|
| P0 $0 | inventory, node 001, portable runtime, signed config, local supervision | preserve mail 14/14, idempotent install, invalid config rejected, resource reserve, process restart and real reboot test or explicit gap |
| P1 | two physical nodes, authenticated LAN mesh and signed config | distinct enrolled keys, encrypted exchange, unauthorized/tampered/replayed rejection, disconnect/reconnect, real stateless failover, no public exposure |
| P2 | encrypted CID storage MVP | real put/get on both nodes, retrieve after either holder loss, corruption/ACL rejection, degraded alert, repair when replacement returns |
| P3 | Hermes distributed compute | authorized source_verify or bounded deterministic job on distinct real host, cancellation, lease expiry, resource enforcement, provenance, duplicate-effect prevention |
| P4 | resilient control plane | three independent voting participants if quorum needed; loss of one, partitions, fencing, safe loss of quorum, backup restore |
| P5 | mail/gateway/FIAM | authorized egress, real external delivery, DNS authentication, queue recovery, bounces, privacy, kill switch and independent review |
| P6 | Aetherion fabric | local/remote model inference, verified artifacts, streaming/Stop/offline, privacy and latency/energy benchmarks |
| P7 | application ecosystem | real Booksmith, DreamWeaver and MoBox workflows; shared identity/storage/compute, tenant isolation and restore |
| P8 | provider continuity | controlled GitHub/Cloudflare outage drills on real isolated services; verify mirrors and migration |
| P9 | owned internet | feasibility, ARIN/upstream/routing/security review; A3 before commitments |
| P10 | voluntary members | accessible enrollment, permissions, quotas, export, revocation, withdrawal; security acceptance |
| P11 | regional/planetary research | measured scale, regional sovereignty, community networks, education/science/knowledge; no claims from lab prototypes |

Original P0–P4 intent preserved: P0 harden, P1 mesh, P2 storage, P3 scheduled mail/gateway (expanded P3–P5), P4 owned internet/incentive decisions (expanded P9 and A3). Target 60s stateless recovery for initial lab, not SLA. Define SLO/RTO/RPO per service and measure before promising availability.

## 6. Smallest executable P1 ($0)

Use existing node 001 and an owner-authorized spare Linux machine on the same trusted LAN. No public tunnel, purchase or DNS changes. Read current port usage and memory/disk first. Reuse existing node enrollment/worker contracts; prototype a version-pinned libp2p transport in existing VPS runtime only if inventory confirms no equivalent. Generate distinct local keys, exchange public enrollment grants out of band, bind only to authorized LAN interface, establish encrypted allowlisted peer streams and signed health/capability/config messages. Reject unknown, revoked, stale and tampered messages; verify exact binary/commit. Run a minimal real stateless internal health/echo service on both, client retries eligible alternate after controlled stop, record timings; restore stopped service. Never dispatch mail twice or move stateful mail/identity for this experiment. Test two-way reconnection; compare CPU/RAM/disk/battery and no port collisions. Record sanitized receipt and rollback (stop new service, revoke grant, remove only its own files). No second device available means physical P1 BLOCKED, not passed. Then one nonsensitive encrypted object, replication and recovery, then one allowlisted Hermes job.

## 7. Autonomous operations and acceptance

Extend existing continuous execution engines: observe desired/actual state, diagnose, check authority, bounded remediation, verify, rollback, record and reconcile. Node health, storage challenges/repair, expired leases, security/credential checks, CI exact-head review, documentation drift and backup restoration. No infinite retries, automatic security weakening, destructive repair without backups or privilege expansion. Separate implementation, CI, physical, independent verification, integration, production authorization and production operation. Fixtures/fault injection only as tests, never operational proof. Independent verifier must not materially implement candidate. Twelve Stone Validators: map existing canonical validators to consent, authorization, integrity, confidentiality, provenance, correctness, resources, resilience, durability, interoperability, independence, recovery; no new doctrine or validator definitions. Dissent and failed evidence must be preserved.

A0/A1 autonomous within existing scope; A2 requires standing grant; A3 founder decisions, including costs, legal, incentives, trust/policy changes and reserved production operations. No new PR unless authorized; use existing branches, respect protection, no force push. Canonical docs are versioned; cross-repo references, not wholesale copies. GitOps nodes consume signed validated release manifests, not mutable branch contents. Record exact evidence and no permanent agent-local-only changes.

Candidate dependencies beyond fabric: Go/existing Node/Python, SQLite/existing Hermes queue, Raft only if needed, rootless OCI/WASI, llama.cpp, Mox, OpenTelemetry, TUF/in-toto, FRRouting and DNS tools. Evaluate versions, licenses, maintenance, negative tests and compatibility before adoption; not a mandate to install all.

## 8. Execution and ledger

1. Inventory current code/branches and reconcile active work; reuse.
2. Register node 001 historical evidence and status; reconcile stale runbook status header with local-only proof.
3. Extend portable node runtime, signed enrollment and bounded health.
4. Enroll second physical node; demonstrate P1; then P2/P3.
5. Assign independent verifier, record exact-head checks and authorized protected integration; preserve holds.
6. Maintain architecture, threat model, dependency ADRs, enrollment, storage/compute/scheduling contracts, recovery, operations, acceptance and roadmap docs under existing docs paths; add only as needed.

For every checkpoint on #82: directive, workstream, repo, branch, base/candidate commit, artifact digest, owner, independent verifier, authority, implementation, CI, physical, security, independent acceptance, main integration, production authorization, evidence, limitations, resource impact, rollback and next action. Use UNVERIFIED/BLOCKED rather than invent results. No deployment or credential mutation authorized by this documentation. First success: two physical enrolled devices, signed config, encrypted communication, replicated object, actual bounded computation and stateless recovery. Third control participant only when needed. Complete before duplicating; integrate before expanding; verify before claiming; protect before exposing.

## 9. Status of this document

Documentation candidate only. No runtime changes, new permissions, spending, deployment, or new PR. Physical node transcript is historical founder evidence; fresh repository reads are not physical verification. Independent acceptance and exact-head CI not established by this document. Revert documentation commit if needed through normal protected workflow.

## Federation communications production requirements (founder clarification, 2026-12-08 PT)

Two required operational planes share existing identity, mail, node enrollment, queue and evidence infrastructure; neither substitutes for the other.

**FIAM transactional email.** Public signup must have a truthful availability policy; email ownership verification, resend, login by supported identifier, password reset, email change, recovery-key fallback, session revocation and account deletion must work on the canonical production host. Preserve existing username accounts, HMAC relay, one-recipient policy, origin allowlist, replay prevention, privacy and sending locks. Reserve capacity for authentication and reset traffic ahead of announcements. Cloudflare Free is a verified-destination pilot only, not unrestricted public signup. No paid dependency assumed. Use authorized actual inboxes for live canaries; local/staging capture is not live delivery evidence. Do not weaken rollback checks.

**Federation node distribution.** Provide authorized operator announcements to eligible enrolled nodes using a stable campaign ID, signed content digest, expiry, explicit audience snapshot, role authorization, per-node idempotency, durable queue, bounded retry/backoff, offline catch-up and acknowledgments. Reuse VPS enrollment and AIFT-OS remote worker/receipt infrastructure; inventory first, no competing broker or identity store. Machine messages use authenticated node transport and signed receipts, with optional individual email to verified authorized operator contacts. Never treat an email as an executable command or enrollment credential. Exclude revoked/quarantined nodes; distinguish offline, failed, expired and acknowledged recipients. No exposed address lists, arbitrary recipients, open relay or bypass of provider caps. Preserve subscription and consent boundaries for nonessential human announcements. Avoid duplicate sends across transport failover; uncertain SMTP acceptance is not proof of non-delivery.

**Acceptance:** actual signup, verification/reset delivery, expiry/replay, two-account isolation and legacy login; signed fan-out to at least two physically distinct enrolled nodes, offline reconnect, duplicate suppression, unauthorized/revoked rejection, receipt reconciliation, capacity reservation, rollback and kill switches. Fleet-level readiness requires real inventory and fleet-level evidence. Report requested, eligible, queued, acknowledged, independently observed delivery, failed, expired and excluded counts separately. No production sends, unlock or deployment authorized merely by this documentation.

**Candidate extensions for future review:** security and operational alerts, release notices, agent coordination notifications, member support routing, consent-based collaboration, governance notices, recovery reporting and optional personal mailboxes. Distinguish transactional, operational and subscribed communications; reserve identity traffic capacity. No public addresses or routes provisioned here.

## Federation Communications release boundaries — sovereign infrastructure first

Founder direction (2026-12-08 PT): sovereign distributed mail precedes dependent member services. This supersedes the earlier roadmap deferring independent SMTP/IMAP to V5. Preserve existing Cloudflare pilot, FIAM and node-announcement engineering and acceptance evidence; do not delete, duplicate, or abandon those candidates. Cloudflare is an optional, restricted transitional transport, not a required dependency or the authoritative mailbox/queue. Existing VPS #68, website #95/#97 and AIFT-OS #224 remain the integration path. No new repository, paid dependency, production DNS change, secret mutation or sending unlock is authorized by documentation alone.

**S0 — sovereign foundation (first production priority).** Commission the existing Mox + signed relay module on an eligible Federation-controlled mail host. Inventory existing hosts before proposing expenditure; public SMTP needs suitable network reachability, stable address, PTR/HELO alignment and mail reputation. Android/Termux and NAT-constrained nodes participate in encrypted private transport, local mail, backup or operator inbox roles, not public SMTP ingress unless independently qualified. Use existing signed enrollment, role policy, private network and release/evidence infrastructure. Establish independent outbound and inbound delivery, TLS, SPF/DKIM/DMARC, abuse prevention, durable queue, encrypted storage, backup and restore. No single writable mailbox/queue may have two unfenced owners. Begin with one active mail host and one independently located recovery peer; use fencing or an independently verified quorum before automatic writable failover, with manual controlled promotion if quorum unavailable. Do not copy live databases or queues using ad hoc file sync; use supported consistent backups, application-aware transfer, encryption and restore drills. Distinguish verified recovery from continuous availability. Establish a provider-neutral relay contract, per-message identity, delivery receipts and safe retries; never automatically resend ambiguous accepted SMTP deliveries through a second provider. Cloudflare may remain a tightly limited fallback or pilot with separate authorization and no claim of independence until sovereign path is proven.

**S1 — live identity and essential communications.** Integrate the verified sovereign relay with FIAM signup, email verification/resend, password reset, recovery keys, account security, session revocation and deletion. Preserve existing abuse and security controls; separate transactional delivery budget from distribution. Use two real authorized inboxes for full live acceptance; capture fixtures remain local-only. Complete signed enrolled-node announcements, consented operator mail distribution, critical operational/security/release notifications, receipt monitoring, bounded recovery and emergency stops. Engineering and protected integration can proceed in parallel with S0; final sovereign production acceptance requires S0 evidence, not simulated delivery or Cloudflare-only acceptance.

**S2–S5 — deferred product expansion.** S2 personal webmail and mailbox UX; S3 contacts, calendars, scheduling, groups and collaboration; S4 consent-based Aetherion assistance and authorized replies; S5 voice/video, real-time messaging and Universal Desktop integration. Further geographic redundancy, advanced multi-writer replication and automated failover beyond the proven S0 design remain phased enhancements, not claims of current functionality.

**Acceptance evidence:** exact-head tests, independent review, real inbound and outbound SMTP between authorized inboxes, DNS authentication, restart and recovery, controlled failover without duplicated accepted messages, two physical enrolled nodes, authorization/revocation, bounded resource usage, backup restore and rollback. Report independently observed delivery separately from relay acceptance, signed node acknowledgement and queued messages. Record all states on canonical #82. No production status claim or sending activation until authorized commissioning and evidence gates pass.

### S0.1 — Residential machines are active Federation infrastructure

Founder clarification: residential desktops, laptops, home servers, Android/Termux devices and other voluntarily enrolled machines shall support the VPS system as service-hosting peers, not merely as clients or a passive backup fleet. The VPS is a replaceable public edge and rendezvous point, not the permanent exclusive owner of mail, storage or compute. Use existing VPS #68 and AIFT-OS #224, existing enrollment, signed manifests and private peer-fabric design in section 3. Do not create a competing control plane.

**Role assignment.** Every enrolled device can advertise consented, measured capabilities (availability, storage, CPU, RAM, bandwidth, network reachability, OS, power and security posture), with explicit quotas and a drain/revoke/uninstall path. A qualified always-on residential server may host authoritative mailbox storage, Mox private submission/IMAP, mail processing and recovery. Other nodes can host isolated encrypted shards or backups, private operator inboxes, announcement receipts, bounded processing, monitoring and eligible application workloads. Public MX and direct SMTP delivery are reserved for nodes that independently pass static-address or equivalent reachability, PTR/HELO, port 25, DNS authentication, reputation and ISP-policy checks. A residential node behind NAT/CGNAT should initiate an encrypted authenticated peer connection; it must not require unsolicited public ingress, bypass ISP restrictions or become an open proxy. Use existing libp2p candidate for application-level peers and WireGuard only where platform capability and authorization permit. No public DHT, arbitrary routing or implicit trust of household LAN devices.

**Mail data plane.** Public Federation gateways handle standards-compliant SMTP and abuse controls, with authenticated private delivery to the appropriate mailbox owner node or durable edge spool. Authenticated clients and residential services submit through an eligible Federation gateway or private relay; retain end-to-end TLS where applicable. Design with more than one eligible public gateway at separate failure domains as a production resilience milestone, not a claim of current inventory. Each mailbox/queue has exactly one fenced writable authority at a time; distribute different mailboxes and workloads among independently enrolled peers, use application-consistent encrypted recovery copies on other peers, and validate recovery/promotion before automated failover. Never expose member content to untrusted peer operators; place plaintext processing only on authorized hosts, otherwise store ciphertext. Preserve data residency/consent and deletion policies. Do not synchronize live Mox databases/queues using generic file sync, grant all peers shared DKIM/signing secrets, or blindly retry uncertain SMTP acceptance. Signed per-node announcements use their existing authenticated transport independently of external SMTP. Reserve transaction/reset delivery capacity.

**Availability and acceptance.** First demonstrate an existing public VPS edge plus a residential mail/service host and a physically distinct recovery peer, using existing resources where available. Prove bidirectional private transport, actual authorized inbound/outbound external mail, local submission, mailbox access, restart and reconnect, revocation, resource caps, two-account isolation, encrypted backup/restore, controlled failover and signed receipts. Demonstrate that an offline residential host can recover queued work and that loss of a VPS does not destroy member data; full public continuity requires a separately qualified replacement/secondary public edge. Report current gateway count, physical node count, roles, failure domains, measured recovery times and unverified gaps without publishing private topology or addresses. Automatic repairs cannot override consent, resource budgets, revocation or emergency stops. No deployment, new spending, DNS changes or live sending is authorized merely by this text.

## Quantum research extension (2026-12-22)
See [Eternal Now Quantum VPS](eternal-now-quantum-vps.md) for a proposed simulation and physical-backend research extension. No production or physical entanglement claim follows from this document.
