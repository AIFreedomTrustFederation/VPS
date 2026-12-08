# Vendored gateway producer (test fixture)

`email.mjs` is a byte-for-byte copy of the Federation gateway's email sender, so
the relay tests exercise the real producer of `x-aift-signature` rather than a
re-implementation.

- Source repo: `AIFreedomTrustFederation/www.aifreedomtrust.com`
- Path: `.github/federation-mcp-candidate/src/email.mjs`
- Commit: `f1328fe7b0c9e2b020a15352e1fd80bba46df4b2` (branch `fiam/fiam41-email-verification`)
- Git blob: `c52fecdd2819da725b8ffa286e2c4fbe9c3212da` (checked by `test/producer-compat.test.mjs`)

`policy.mjs` here is a minimal test stub, not the gateway's policy module.
If the gateway changes its signing format, refresh this copy and the pinned blob.
