# V81 — First Holographic Sovereign Node

Universal Node Distribution first executable slice.

## Reuse (no new repository, no duplicate engines)

- Existing `aift.node.schema.yml` (extended conceptually to v1.1)
- VPS `ops/profiles.py`, sovereign-runner, storage, Compose lab
- AIFT-OS Compose / Runtime / Forge interfaces (coordination, not reimplementation)
- AIFT-Genesis identity foundations (enrollment binding point)
- Hermes Living Genome Phase I package (public knowledge only)

## Contract

See `ops/node/contract.py`.

Supports:
- Unique node identity (Ed25519-style fingerprint)
- Authenticated enrollment
- Capability and resource discovery
- Native Compose module installation
- Health/availability (via existing profiles)
- Governed workload admission (enrollment + trust_level gate)
- Revocation
- Persistent state and verified recovery
- Portable Living Genome inheritance (public package only; private material rejected)

Same distribution; privileges determined by operator_class, trust_level and resources.
Architectures: linux-amd64 (fixture), extensible to android-arm64 / linux-arm64 (Termux / private nodes).

## Local acceptance

```sh
python3 -m ops.node.acceptance
```

Executes the ten required steps as an isolated local integration fixture.

**Explicit non-claims:**
- Not independent physical node acceptance.
- Not production commissioned.
- Not a second identity database or execution engine.
- Private records, credentials and balances are never inherited.

## Next

- Bind enrollment to real Federation Identity Center / Genesis when the interface is available.
- Wire Compose module install to existing AIFT-OS native Compose lifecycle.
- Coordinate with Hermes for the exact Living Genome package artifact and content-integrity pin.
- Promote to physical Termux + VPS pair when authorized host access exists.
