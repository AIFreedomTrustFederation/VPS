"""
V81 — First Holographic Sovereign Node local acceptance scenario.

Executes the ten required steps as an isolated local integration fixture.
Does not represent simulated nodes as physically independent machines.
Does not claim production or independent physical acceptance.

Run: python3 -m ops.node.acceptance
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .contract import SovereignNode, GENOME_PACKAGE_ID


def run_acceptance() -> dict:
    results = []
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)
        node = SovereignNode(state)

        # 1. Node initialization
        identity = node.initialize()
        results.append({"step": 1, "name": "initialization", "status": "pass", "node_id": identity.node_id})

        # 2. Identity establishment
        assert identity.public_key_fingerprint
        results.append({"step": 2, "name": "identity", "status": "pass"})

        # 3. Authenticated enrollment
        enrollment = node.enroll(federation_token="fixture-token")
        results.append({"step": 3, "name": "enrollment", "status": "pass", "receipt": enrollment})

        # 4. Capability advertisement
        caps = node.advertise_capabilities()
        results.append({"step": 4, "name": "capability_advertisement", "status": "pass", "architecture": caps.architecture})

        # 5. Native module installation
        mod = node.install_module("living-genome-adapter", "0.1.0")
        results.append({"step": 5, "name": "module_installation", "status": "pass", "module": mod})

        # 6. Verified package transfer (public Living Genome only)
        public_genome = {
            "package_id": GENOME_PACKAGE_ID,
            "version": "phase-i",
            "public_knowledge": ["tree-of-life", "covenant", "schemas"],
            "immutable_id": "sha256:placeholder-phase-i",
        }
        transfer = node.acquire_living_genome(public_genome)
        results.append({"step": 6, "name": "package_transfer", "status": "pass", "transfer": transfer})

        # 7. Successful local installation and readback
        readback = node.readback()
        assert readback["genome"]["package_id"] == GENOME_PACKAGE_ID
        results.append({"step": 7, "name": "install_and_readback", "status": "pass"})

        # 8. Restart and state recovery
        recovery = node.restart()
        assert recovery["status"] == "recovered"
        assert node.genome_package is not None
        results.append({"step": 8, "name": "restart_recovery", "status": "pass"})

        # 9. Rejection of unauthorized operations
        node.revoke()
        try:
            node.install_module("unauthorized")
            results.append({"step": 9, "name": "reject_unauthorized", "status": "fail"})
        except PermissionError:
            results.append({"step": 9, "name": "reject_unauthorized", "status": "pass"})

        # 10. Revocation and governed removal
        assert node.revoked is True
        results.append({"step": 10, "name": "revocation", "status": "pass"})

    passed = sum(1 for r in results if r["status"] == "pass")
    receipt = {
        "schema": "aift.node.acceptance.v81",
        "fixture": "local-isolated",
        "physical_independent": False,
        "production": False,
        "steps": results,
        "passed": passed,
        "total": 10,
        "outcome": "PASS" if passed == 10 else "FAIL",
    }
    return receipt


if __name__ == "__main__":
    receipt = run_acceptance()
    print(json.dumps(receipt, indent=2))
    raise SystemExit(0 if receipt["outcome"] == "PASS" else 1)
