"""
V83 — Native integration acceptance.

Exercises real Ed25519 proof-of-possession (same primitive as AIFT-OS evidence)
and content digest verification. Observed verification result is outside the
node's own state records.
"""

from __future__ import annotations

import json
import platform
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from .contract import SovereignNode, GENOME_PACKAGE_ID, GENOME_SOURCE_COMMIT


def run_acceptance() -> dict:
    results = []
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)
        node = SovereignNode(state)

        identity = node.initialize()
        assert identity.architecture == platform.machine()
        results.append({"step": 1, "name": "init_real_ed25519", "status": "pass"})

        # Proof of possession — observed outside state
        challenge = b"aift-v83-challenge"
        sig_hex = node.proof_of_possession(challenge)
        pub = load_pem_public_key(identity.public_key_pem.encode())
        pub.verify(bytes.fromhex(sig_hex), challenge)  # raises if invalid
        results.append({"step": 2, "name": "proof_of_possession_verified", "status": "pass"})

        try:
            node.enroll()
            results.append({"step": 3, "name": "reject_absent_credential", "status": "fail"})
        except PermissionError:
            results.append({"step": 3, "name": "reject_absent_credential", "status": "pass"})

        enrollment = node.enroll(federation_token="real-credential", challenge=challenge)
        assert enrollment["proof_of_possession"] is True
        results.append({"step": 3, "name": "enrollment_with_pop", "status": "pass"})

        caps = node.advertise_capabilities()
        assert "storage_total_gb" in caps.resources
        assert caps.resources["memory_gb"] == "unknown" or isinstance(caps.resources["memory_gb"], (int, float))
        results.append({"step": 4, "name": "real_resource_observation", "status": "pass"})

        mod = node.install_module("living-genome-adapter")
        assert mod["status"] == "recorded-pending-native"
        results.append({"step": 5, "name": "module_pending_native", "status": "pass"})

        public_genome = {
            "genomeId": GENOME_PACKAGE_ID,
            "provenance": {"sourceCommit": GENOME_SOURCE_COMMIT},
            "content": {"chapters": ["public"]},
            "content_sha256": __import__("hashlib").sha256(
                json.dumps({"chapters": ["public"]}, sort_keys=True).encode()
            ).hexdigest(),
        }
        transfer = node.acquire_living_genome(public_genome)
        results.append({"step": 6, "name": "genome_content_verified", "status": "pass"})

        # Tamper test
        try:
            bad = dict(public_genome)
            bad["content"] = {"chapters": ["tampered"]}
            node.acquire_living_genome(bad)
            results.append({"step": 6, "name": "reject_tampered_content", "status": "fail"})
        except ValueError:
            results.append({"step": 6, "name": "reject_tampered_content", "status": "pass"})

        node.restart()
        node.revoke()
        try:
            node.install_module("unauthorized")
            results.append({"step": 9, "name": "reject_after_revoke", "status": "fail"})
        except PermissionError:
            results.append({"step": 9, "name": "reject_after_revoke", "status": "pass"})

    passed = sum(1 for r in results if r["status"] == "pass")
    total = len(results)
    receipt = {
        "schema": "aift.node.acceptance.v83",
        "fixture": "local-integration",
        "physical_independent": False,
        "production": False,
        "native_integration": "Ed25519 proof-of-possession (AIFT-OS evidence primitive)",
        "observed_outside_state": "signature verified by independent public-key check",
        "steps": results,
        "passed": passed,
        "total": total,
        "outcome": "PASS" if passed == total else "FAIL",
    }
    return receipt


if __name__ == "__main__":
    receipt = run_acceptance()
    print(json.dumps(receipt, indent=2))
    raise SystemExit(0 if receipt["outcome"] == "PASS" else 1)
