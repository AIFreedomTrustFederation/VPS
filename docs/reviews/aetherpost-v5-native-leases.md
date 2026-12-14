# AetherPost V5 — receiver-authoritative Native Execution Leases

Status: implementation candidate; independent component and loopback transport acceptance passed; full relay and physical-node acceptance pending; production not authorized.

Parent: V4 candidate 4c8aa25313a276d6c785840de93006159aae5161.

## Contract

- Each receiving node is the sole durable authority for an operation at that node. The sender signs a versioned request with its pinned Ed25519 identity. The request binds sender, receiver, UUID logical operation ID, SHA-256 digest of the original exact envelope bytes, attempt UUID and request time.
- The receiver records the sender/digest binding and issues a signed grant carrying a monotonically increasing generation, issue time and expiry. No overlapping grant for another attempt is issued. The same signed request may receive the original active grant within its freshness window. Requests are accepted at most 15 seconds old or 5 seconds ahead; the receiver persists an observed clock watermark and rejects clock rollback.
- The general protocol caps grants at 600000 ms. Mail grants use 30000 ms, a narrower bounded execution window. The recipient compares the exact active grant and verifies proof of possession by the pinned sender before running its synchronous storage boundary. Expired or superseded grants cannot start storage or obtain a duplicate acknowledgment. A durable writer transaction serializes grant issuance with the effect. An effect already started may finish under the lock; this does not promise arbitrary asynchronous task cancellation.
- The receiver keeps the original signed receipt contract; content and recipient are verified by the sender, not just an HTTP status. The receipt proves storage of the exact message, not a separately signed lease generation. The original encrypted queue identity is retained across retries. Kill-switch state and message expiry are checked again after remote grant acquisition.
- No shared external lease service or new npm dependency. Node >=22.13 and SQLite-compatible local filesystem required. Static node pins and the local receiver database are the trust roots, not a decentralized consensus system. Do not copy, roll back, replace or share a live database across hosts. Keep one authoritative receiver and stable node/key identity per storage scope.

## Strict native relay configuration

The existing relay remains in compatibility mode unless MAIL_NATIVE_REQUIRE_LEASES=1 is explicitly set. Strict mode requires MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS=1, MAIL_NATIVE_NODE_ID, MAIL_NATIVE_RECEIPT_KEY_FILE, MAIL_MAILBOX_KEY_FILE, and MAIL_NATIVE_LEASE_PEERS_FILE. The last is a trusted operator-controlled JSON array of objects containing nodeId and publicKeyFile (Ed25519 PEM). Configure both peers with each other's public keys and each outgoing route with its existing receiptNodeId and receiptPublicKeyFile. A node with outbound native routes also needs MAIL_OUTBOX_DIR and MAIL_OUTBOX_KEY_FILE. Use HTTPS in production; loopback HTTP is test-only. Each node's native-lease.sqlite is persisted under MAIL_RELAY_STATE_DIR and must stay private and durable. Both parties must opt into strict mode; no silent fallback from strict outbound transport to legacy delivery. Gateway /v1/send and non-native SMTP retain their existing security contracts. No deployment config or secrets changed.

## Evidence and limitations

Independent Node 22.16.0 Linux: node --check on four reconstructed source files; git hash-object matched repository blobs exactly. node --test on the two exact new test files: 10/10 pass, 0 fail, 0 skip. Six authority cases cover signed exact binding, restart generation, expiry, forged requests/grants, wrong proof/digest, sender binding, durable clock rollback, capacity and synchronous effect retry. Four real loopback HTTP cases exercise actual deliverOutboxJob, LeaseAuthority, request HMAC and pinned receipt verification against a test receiver/effect (not the complete production relay or physical nodes). The full existing two-process encrypted outbox test now runs both compatibility and strict-lease modes with missing-lease rejection on new and duplicate messages; committed, not locally executed because GitHub cloning was blocked by DNS. SQLite emits an experimental API warning on Node 22.16.

Exact locally executed blob IDs:
- native-lease.mjs caf4cd8793a506585d552dd759509107c1c06096
- native-delivery.mjs d29d67bea316bd220e03fd87c4027f56fecd1ec2
- native-receipt.mjs dffdd6c91909c1266fa3d913399ded62b7b27bf4
- signature.mjs f061a0089a1f235c4ab620c2eac5d7ae3d602527
- native-lease.test.mjs 5b968d8442f8b687a83cee1038c8b038795783dd
- native-lease-http.test.mjs 726eb3808c793ba5c12da40e79e4f927ed2ff1fb

Release blockers: independently execute exact-head full suite and physical nodes; configure authenticated key enrollment, revocation and rotation; design safe tombstone retention and quota recovery (100000 bindings cap; no automatic pruning), per-peer admission and abuse controls; crash-consistent caller idempotency and rate accounting; FIAM account isolation; independently enforce deployment environment and supervisor; resolve cross-authority failover with quorum/consensus or a separately reviewed equivalent and anti-rollback restoration. Local receiver authority is a scoped enforcement mechanism, not network-wide fencing, cross-node consensus, or a general distributed task engine. No live deployment, production activation, main merge, paid service or secrets exposed.
