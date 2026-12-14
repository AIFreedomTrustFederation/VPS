# AetherPost V4 — ALO’ha engineering increment

Parent: Hermes V3 630dfc782460569adc629f4fe9b73e706f5c9f53. Separate stacked review branch; production disabled/not authorized. Source implementation only until exact-head tests and independent acceptance complete.

Implemented in this increment:
- Kill switch checked at startup and scheduled drain, immediate queue drain and before each new native transport; already-in-flight work may finish and record its receipt.
- Receiver no-clobber atomic file commit, file and directory fsync before returning; actual power-loss acceptance remains required.
- Loopback-only explicit HTTP fixtures.
- Optional AES-256-GCM receiving storage, unique nonce and per-record ID-bound AAD; set MAIL_MAILBOX_KEY_FILE to a private 0600 file with a high-entropy 32-byte independent key. Use a fresh mailbox directory only. Marker rejects wrong key and missing-key startup; existing plaintext records require an authorized offline migration. This is node-wide at-rest encryption, not FIAM tenant isolation or end-to-end encryption.
- Optional pinned Ed25519 signed storage acknowledgments, distinct from request HMAC: configure MAIL_NATIVE_NODE_ID and MAIL_NATIVE_RECEIPT_KEY_FILE (private 0600 PEM), route receiptNodeId and receiptPublicKeyFile (public PEM). MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS=1 requires own signing identity and all configured routes pinned. A pinned route cannot fall back to unsigned receipts. Existing unpinned compatibility remains non-production. Static pins are not a complete enrollment, discovery, rotation or revocation protocol.
- Regression coverage and existing local QA workflow now explicitly run relay, compose and Termux tests; Docker image copies mailbox viewer assets. No additional paid service or workflow was created.

Remaining: crash-consistent caller admission and rate accounting; strict fencing and cross-process quotas; dedupe retention and erasure contract; FIAM per-account authorization and mailbox keys; migration and rotation/revocation/backup restoration; authenticated node discovery; physical independent hosts, persistent supervision, independent review and authorized production commissioning. Do not enable a live relay based on this document. Native Runtime extraction follows proven service reuse.

Validation: run npm --prefix ops/mail/relay test, npm run qa:local, python3 -B tests/test-mail-compose.py, python3 -B tests/test-mail-termux.py, git diff --check. Record actual pass/fail/skip and exact head. Local GitHub checkout in ChatGPT environment blocked by DNS; no locally executed acceptance claimed.

## Local queue ownership and admission follow-up

Replaces V3's age-based lock stealing with SQLite OS-backed writer transactions on two private coordination files (`.drain.sqlite`, `.admission.sqlite`). They contain no message payload or keys. The drain transaction remains exclusively held while transport is in flight; local OS process death releases it. Admission and terminal cleanup are serialized separately, including the count-before-create quota check. Do not unlink or replace either coordination file while any relay is running. All workers must use the same configured record quota.

Requires Node >=22.13 with built-in SQLite, and a local filesystem supporting reliable SQLite advisory locking. The 10-minute monotonic drain budget blocks new attempts and terminal writes after the deadline; an already-running transport may finish, and an indefinitely hung worker must be terminated by supervision. This is NOT a distributed fencing token, remote-side lease enforcement or proof of multi-host ownership. Never put these files on unsupported shared/network storage.

Upgrade/rollback: stop ALL old and new relay processes before any storage migration. Preserve the encrypted records and their original key; inspect and remove an orphaned legacy `.lock` only after confirming all old writers are stopped. The new runtime refuses startup with a legacy lock. Do not mix old/new writers or replace lock inodes online. No automatic deletion of queue records or old keys is introduced.

Exact source blob `6af59f2dda884d128640f583de1abd1927e8d13f` (commit `2e8888fb9ac2b1e905df5b4c805a4d58b56ed225`) was reconstructed and hash-checked in the independent ChatGPT Linux runtime, Node 22.16.0. Syntax check passed. Independent targeted test harness: 6/6 passed, including same-process exclusion; real child process SIGKILL recovery and admission while transport is in flight; six simultaneous processes constrained to quota one; legacy lock rejection; encrypted retry/terminal record/cleanup; disablement and wrong receipt. SQLite emitted its Node 22 experimental API warning. The repository test suite has additional committed regressions; full exact-head checkout and hosted acceptance are not claimed here. Local checkout DNS unavailable. No physical-node or production deployment acceptance.

Remaining before production: distributed fencing and mandatory remote lease enforcement, authenticated caller idempotency and crash-consistent rate accounting, per-account isolation, key lifecycle and revocation, discovery, retention/erasure, physical nodes and independently verified commissioning.
