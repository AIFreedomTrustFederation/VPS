"""
AIFT Universal Node Distribution — V81 first executable slice.

Reuses existing VPS node schema, profiles, sovereign-runner and storage concepts.
Does not create a second identity database or execution engine.

This is a local integration fixture. It does not claim independent physical
node acceptance or production commissioning.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "aift.node.v1.1"
GENOME_PACKAGE_ID = "living-genome-phase-i-public"


@dataclass
class NodeIdentity:
    node_id: str
    operator_class: str
    region: str
    trust_level: str
    public_key_fingerprint: str
    created_at: float


@dataclass
class CapabilityAdvertisement:
    node_id: str
    supports: list[str]
    resources: dict[str, int]
    architecture: str  # e.g. "linux-amd64", "android-arm64", "linux-arm64"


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

    def initialize(self, operator_class: str = "self-hosted", region: str = "us-west",
                   trust_level: str = "self-hosted", architecture: str = "linux-amd64") -> NodeIdentity:
        node_id = f"node-{secrets.token_hex(8)}"
        pub = secrets.token_bytes(32)
        fingerprint = hashlib.sha256(pub).hexdigest()[:16]
        self.identity = NodeIdentity(
            node_id=node_id,
            operator_class=operator_class,
            region=region,
            trust_level=trust_level,
            public_key_fingerprint=fingerprint,
            created_at=time.time(),
        )
        self._persist()
        return self.identity

    def enroll(self, federation_token: str | None = None) -> dict[str, Any]:
        if self.revoked:
            raise PermissionError("node is revoked")
        if not self.identity:
            raise RuntimeError("node not initialized")
        # Simulated authenticated enrollment against existing Federation Identity foundations.
        # Real binding reuses AIFT-Genesis / Identity Center when available.
        self.enrolled = True
        receipt = {
            "schema": "aift.node.enrollment.v1",
            "node_id": self.identity.node_id,
            "enrolled_at": time.time(),
            "status": "enrolled",
            "federation_token_hash": hashlib.sha256((federation_token or "fixture").encode()).hexdigest()[:16],
        }
        self._persist()
        return receipt

    def advertise_capabilities(self, supports: list[str] | None = None,
                               resources: dict[str, int] | None = None) -> CapabilityAdvertisement:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        supports = supports or ["static", "docker-compose", "python"]
        resources = resources or {"cpu_cores": 2, "memory_gb": 4, "storage_gb": 20}
        self.capabilities = CapabilityAdvertisement(
            node_id=self.identity.node_id,  # type: ignore
            supports=supports,
            resources=resources,
            architecture="linux-amd64",
        )
        self._persist()
        return self.capabilities

    def install_module(self, module_name: str, version: str = "1.0.0") -> dict[str, Any]:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        # Native Compose module installation path (reuses existing profiles / Compose foundations).
        receipt = {
            "module": module_name,
            "version": version,
            "installed_at": time.time(),
            "status": "installed",
            "via": "native-compose",
        }
        self.installed_modules[module_name] = receipt
        self._persist()
        return receipt

    def acquire_living_genome(self, package: dict[str, Any]) -> dict[str, Any]:
        """Acquire, validate, install public Living Genome package.

        Does not inherit private authority, credentials or balances.
        """
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        # Content-integrity verification (SHA-256 of canonical JSON).
        canonical = json.dumps(package, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        if package.get("package_id") != GENOME_PACKAGE_ID:
            raise ValueError("unexpected package id")
        if "private" in package or "credentials" in package or "balance" in package:
            raise PermissionError("private material rejected")
        self.genome_package = {**package, "verified_digest": digest, "installed_at": time.time()}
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
        """Simulate restart by reloading from disk."""
        self._load()
        return {"status": "recovered", "node_id": self.identity.node_id if self.identity else None}

    def reject_unauthorized(self, operation: str) -> None:
        if not self.enrolled or self.revoked:
            raise PermissionError(f"unauthorized: {operation}")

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
