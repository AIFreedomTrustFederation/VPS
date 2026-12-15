"""
V82 — Sovereign Node acceptance (reduces simulated success).

Requires actual host observation, pinned Living Genome provenance,
and rejects missing credentials / private material.
Still a local integration fixture; independent physical acceptance remains separate.
"""

from __future__ import annotations

import json
import platform
import tempfile
from pathlib import Path

from .contract import SovereignNode, GENOME_PACKAGE_ID, GENOME_SOURCE_COMMIT


def run_acceptance() -> dict:
    results = []
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)
        node = SovereignNode(state)

        # 1-2. Init + identity with real architecture
        identity = node.initialize()
        assert identity.architecture == platform.machine()
        results.append({"step": 1, "name": "initialization", "status": "pass", "arch": identity.architecture})

        # 3. Enrollment requires credential
        try:
            node.enroll()
            results.append({"step": 3, "name": "enrollment_reject_absent", "status": "fail"})
        except PermissionError:
            results.append({"step": 3, "name": "enrollment_reject_absent", "status": "pass"})
        enrollment = node.enroll(federation_token="real-credential-placeholder")
        results.append({"step": 3, "name": "enrollment", "status": "pass"})

        # 4. Capability from real host
        caps = node.advertise_capabilities()
        assert caps.architecture == platform.machine()
        assert caps.resources["cpu_cores"] >= 1
        results.append({"step": 4, "name": "capability_from_host", "status": "pass"})

        # 5. Module (recorded pending native)
        mod = node.install_module("living-genome-adapter")
        assert mod["status"] == "recorded-pending-native"
        results.append({"step": 5, "name": "module_recorded", "status": "pass"})

        # 6. Living Genome with pinned provenance
        public_genome = {
            "genomeId": GENOME_PACKAGE_ID,
            "provenance": {"sourceCommit": GENOME_SOURCE_COMMIT},
            "public_knowledge": ["tree-of-life", "covenant"],
        }
        transfer = node.acquire_living_genome(public_genome)
        assert transfer["package_id"] == GENOME_PACKAGE_ID
        results.append({"step": 6, "name": "genome_pinned", "status": "pass"})

        # Reject private
        try:
            node.acquire_living_genome({"genomeId": GENOME_PACKAGE_ID, "private": True})
            results.append({"step": 6, "name": "reject_private", "status": "fail"})
        except PermissionError:
            results.append({"step": 6, "name": "reject_private", "status": "pass"})

        # 7-8. Readback + recovery
        node.readback()
        recovery = node.restart()
        assert recovery["status"] == "recovered"
        results.append({"step": 7, "name": "readback_recovery", "status": "pass"})

        # 9-10. Revocation
        node.revoke()
        try:
            node.install_module("unauthorized")
            results.append({"step": 9, "name": "reject_after_revoke", "status": "fail"})
        except PermissionError:
            results.append({"step": 9, "name": "reject_after_revoke", "status": "pass"})
        results.append({"step": 10, "name": "revocation", "status": "pass"})

    passed = sum(1 for r in results if r["status"] == "pass")
    total = len(results)
    receipt = {
        "schema": "aift.node.acceptance.v82",
        "fixture": "local-integration",
        "physical_independent": False,
        "production": False,
        "host_arch": platform.machine(),
        "steps": results,
        "passed": passed,
        "total": total,
        "outcome": "PASS" if passed == total else "FAIL",
        "remaining": [
            "P0 full Identity Center binding",
            "P1 AIFT-OS modulectl process execution",
            "P2 exact Hermes package pin and dependency closure",
            "P4 concurrency protection and backup",
            "independent physical node acceptance",
        ],
    }
    return receipt


if __name__ == "__main__":
    receipt = run_acceptance()
    print(json.dumps(receipt, indent=2))
    raise SystemExit(0 if receipt["outcome"] == "PASS" else 1)
