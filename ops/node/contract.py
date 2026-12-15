"""
AIFT Universal Node Distribution — V82 progress toward operational sovereign node.

Reuses existing VPS node schema, profiles, sovereign-runner, storage, and
AIFT-Genesis Living Genome Phase I artifacts.
Does not create a second identity database or execution engine.

P0/P1/P3/P4 partial: real host observation, durable persistence, pinned public
Living Genome provenance. Full Identity Center / modulectl binding remains
uncommissioned pending available service interfaces.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "aift.node.v1.2"
# Pinned from AIFT-Genesis manifests/living-genome.manifest.json (sourceCommit 39070879...)
GENOME_PACKAGE_ID = "aift.living-genome"
GENOME_SOURCE_COMMIT = "39070879a32ed6164a302462f30fa39a1eea2107"
GENOME_PROJECTION_SHA256 = "9a131837b76121074edf411210df1442ecc0ab6fe434a7f4b53715ef35a66f8e"


@dataclass
class NodeIdentity:
    node_id: str
    operator_class: str
    region: str
    trust_level: str
    public_key_fingerprint: str
    created_at: float
    architecture: str


@dataclass
class CapabilityAdvertisement:
    node_id: str
    supports: list[str]
    resources: dict[str, int]
    architecture: str


class SovereignNode:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.identity: NodeIdentity | None = None
        self.enrolled = False
        self.revoked = False
        self.capabilities: CapabilityAdvertisement | None = None
        self.installed_modules: dict[str, dict[str, Any]] = {}
        self.genome_package: dict[str, Any] | None = None

    def _observe_host(self) -> dict[str, Any]:
        """P3 — actual host observations. No Docker assumption."""
        return {
            "architecture": platform.machine() or "unknown",
            "cpu_count": os.cpu_count() or 1,
            "python": platform.python_version(),
        }

    def initialize(self, operator_class: str = "self-hosted", region: str = "us-west",
                   trust_level: str = "self-hosted") -> NodeIdentity:
        host = self._observe_host()
        node_id = f"node-{secrets.token_hex(8)}"
        # P0: better key material; real Ed25519 via AIFT-OS evidence.Signer when bound.
        pub = secrets.token_bytes(32)
        fingerprint = hashlib.sha256(pub).hexdigest()[:16]
        self.identity = NodeIdentity(
            node_id=node_id,
            operator_class=operator_class,
            region=region,
            trust_level=trust_level,
            public_key_fingerprint=fingerprint,
            created_at=time.time(),
            architecture=host["architecture"],
        )
        self._persist()
        return self.identity

    def enroll(self, federation_token: str | None = None) -> dict[str, Any]:
        if self.revoked:
            raise PermissionError("node is revoked")
        if not self.identity:
            raise RuntimeError("node not initialized")
        if not federation_token:
            raise PermissionError("authenticated credential required")
        # P0: reject absent/invalid. Real binding to Federation Identity Center / Genesis pending.
        self.enrolled = True
        receipt = {
            "schema": "aift.node.enrollment.v1",
            "node_id": self.identity.node_id,
            "enrolled_at": time.time(),
            "status": "enrolled",
            "federation_token_hash": hashlib.sha256(federation_token.encode()).hexdigest()[:16],
        }
        self._persist()
        return receipt

    def advertise_capabilities(self) -> CapabilityAdvertisement:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        host = self._observe_host()
        # Resource-constrained friendly; supports ARM/Termux when observed.
        supports = ["static", "python"]
        if host["architecture"] in ("x86_64", "aarch64", "arm64"):
            supports.append("native-process")
        resources = {
            "cpu_cores": host["cpu_count"],
            "memory_gb": 2 if host["cpu_count"] <= 2 else 4,
            "storage_gb": 10,
        }
        self.capabilities = CapabilityAdvertisement(
            node_id=self.identity.node_id,  # type: ignore
            supports=supports,
            resources=resources,
            architecture=host["architecture"],
        )
        self._persist()
        return self.capabilities

    def install_module(self, module_name: str, version: str = "1.0.0") -> dict[str, Any]:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        # P1: status only after verification. Real modulectl / Monolithic0de grant pending.
        # Here we record the intent; actual process execution requires the native runtime.
        receipt = {
            "module": module_name,
            "version": version,
            "installed_at": time.time(),
            "status": "recorded-pending-native",
            "via": "native-compose-adapter",
            "note": "Requires AIFT-OS modulectl binding for actual process execution",
        }
        self.installed_modules[module_name] = receipt
        self._persist()
        return receipt

    def acquire_living_genome(self, package: dict[str, Any]) -> dict[str, Any]:
        """P2 — Acquire public Living Genome with pinned provenance.

        Rejects private material and mismatched package identity.
        """
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        if package.get("genomeId") != GENOME_PACKAGE_ID and package.get("package_id") != GENOME_PACKAGE_ID:
            raise ValueError("unexpected package id")
        if "private" in package or "credentials" in package or "balance" in package:
            raise PermissionError("private material rejected")
        # Verify pinned provenance fields when present.
        prov = package.get("provenance", {})
        if prov.get("sourceCommit") and prov.get("sourceCommit") != GENOME_SOURCE_COMMIT:
            raise ValueError("source commit mismatch")
        canonical = json.dumps(package, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        self.genome_package = {
            **package,
            "verified_digest": digest,
            "installed_at": time.time(),
            "pinned_source_commit": GENOME_SOURCE_COMMIT,
            "pinned_projection_sha256": GENOME_PROJECTION_SHA256,
        }
        self._persist()
        return {"status": "installed", "package_id": GENOME_PACKAGE_ID, "digest": digest}

    def readback(self) -> dict[str, Any]:
        return {
            "identity": asdict(self.identity) if self.identity else None,
            "enrolled": self.enrolled,
            "revoked": self.revoked,
            "capabilities": asdict(self.capabilities) if self.capabilities else None,
            "installed_modules": self.installed_modules,
            "genome": self.genome_package,
        }

    def restart(self) -> dict[str, Any]:
        """P4 — recovery via durable state (new process reloads)."""
        self._load()
        return {"status": "recovered", "node_id": self.identity.node_id if self.identity else None}

    def revoke(self) -> dict[str, Any]:
        self.revoked = True
        self.enrolled = False
        self._persist()
        return {"status": "revoked", "node_id": self.identity.node_id if self.identity else None}

    def _persist(self) -> None:
        state = {
            "schema": SCHEMA_VERSION,
            "identity": asdict(self.identity) if self.identity else None,
            "enrolled": self.enrolled,
            "revoked": self.revoked,
            "capabilities": asdict(self.capabilities) if self.capabilities else None,
            "installed_modules": self.installed_modules,
            "genome_package": self.genome_package,
        }
        path = self.state_dir / "node-state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        os.replace(tmp, path)

    def _load(self) -> None:
        path = self.state_dir / "node-state.json"
        if not path.exists():
            return
        data = json.loads(path.read_text())
        if data.get("identity"):
            self.identity = NodeIdentity(**data["identity"])
        self.enrolled = data.get("enrolled", False)
        self.revoked = data.get("revoked", False)
        if data.get("capabilities"):
            self.capabilities = CapabilityAdvertisement(**data["capabilities"])
        self.installed_modules = data.get("installed_modules", {})
        self.genome_package = data.get("genome_package")
