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
