# Vendored gateway producer (test fixture)

`email.mjs` is a byte-for-byte copy of the Federation gateway's email sender, so
the relay tests exercise the real producer of `x-aift-signature` rather than a
re-implementation.

- Source repo: `AIFreedomTrustFederation/www.aifreedomtrust.com`
- Path: `.github/federation-mcp-candidate/src/email.mjs`
- Commit: `ab8d71064e3691ea1d9a16994e6c3f730eab7751` (branch `fiam/fiam41-email-verification`)
- Git blob: `e80bc9c796a006a1733a6c8075365a3c343f13e5` (checked by `test/producer-compat.test.mjs`)

`policy.mjs` here is a minimal test stub, not the gateway's policy module.
If the gateway changes its signing format, refresh this copy and the pinned blob.
