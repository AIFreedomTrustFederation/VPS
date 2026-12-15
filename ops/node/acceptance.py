"""
V85 — Regression acceptance for independent V84 defects.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from .contract import SovereignNode, GENOME_PROJECTION_SHA256


def run_acceptance() -> dict:
    results = []
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)

        # Fail-closed verifier by default
        node = SovereignNode(state)
        node.initialize()

        # Prefix-only token rejected
        try:
            node.enroll(federation_token="fiam-grant-fake", challenge=b"aift-v85-challenge-32b!!")
            results.append({"name": "reject_unissued_prefix", "status": "fail"})
        except PermissionError:
            results.append({"name": "reject_unissued_prefix", "status": "pass"})

        # With an injected verifier that accepts only a known grant
        def accept_known(token: str, node_id: str) -> bool:
            return token == "fiam-grant-issued-v85-test"

        node2 = SovereignNode(state, grant_verifier=accept_known)
        node2.initialize()
        challenge = b"aift-v85-fresh-challenge-32"
        node2.enroll(federation_token="fiam-grant-issued-v85-test", challenge=challenge)
        results.append({"name": "enrollment_with_verifier", "status": "pass"})

        # Replay rejected (durable)
        try:
            node2.enroll(federation_token="fiam-grant-issued-v85-test", challenge=challenge)
            results.append({"name": "reject_replay", "status": "fail"})
        except PermissionError:
            results.append({"name": "reject_replay", "status": "pass"})

        # Genome: original bytes path — only matching digest installs
        fake_bytes = b'{"kind":"aift-flight-paper-projection"}'
        try:
            node2.acquire_living_genome(fake_bytes)
            results.append({"name": "reject_wrong_digest", "status": "fail"})
        except ValueError:
            results.append({"name": "reject_wrong_digest", "status": "pass"})

        # Key file permissions
        key_path = state / "node-key.pem"
        mode = key_path.stat().st_mode & 0o777
        results.append({"name": "key_permissions_0600", "status": "pass" if mode == 0o600 else "fail"})

        # Revocation durable across instances
        node2.revoke()
        node3 = SovereignNode(state, grant_verifier=accept_known)
        node3._load()
        try:
            node3.install_module("test")
            results.append({"name": "revoke_across_instances", "status": "fail"})
        except PermissionError:
            results.append({"name": "revoke_across_instances", "status": "pass"})

    passed = sum(1 for r in results if r["status"] == "pass")
    total = len(results)
    receipt = {
        "schema": "aift.node.acceptance.v85",
        "fixture": "local-integration",
        "physical_independent": False,
        "production": False,
        "independent_defects_addressed": [
            "unissued prefix",
            "original-bytes genome digest",
            "0600 key file",
            "durable revocation",
            "durable challenge",
        ],
        "steps": results,
        "passed": passed,
        "total": total,
        "outcome": "PASS" if passed == total else "FAIL",
        "remaining": [
            "actual FIAM/FUIP Identity Center API binding",
            "genuine projection bytes install (requires matching digest supply)",
            "modulectl process lifecycle",
        ],
    }
    return receipt


if __name__ == "__main__":
    receipt = run_acceptance()
    print(json.dumps(receipt, indent=2))
    raise SystemExit(0 if receipt["outcome"] == "PASS" else 1)
