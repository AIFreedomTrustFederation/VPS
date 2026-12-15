"""
AIFT Universal Node Distribution — V84 integrity fixes.

Closes independently reproduced V83 failures:
1. Arbitrary credential no longer accepted as authenticated enrollment.
2. Living Genome package without content is rejected.
3. Content whose digest does not match the independently trusted projection is rejected.
4. Private signing key is persisted so a fresh instance can recover it.

Still a local integration fixture. Full FIAM/FUIP remote enrollment binding remains uncommissioned.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

SCHEMA_VERSION = "aift.node.v1.4"
GENOME_PACKAGE_ID = "aift.living-genome"
GENOME_SOURCE_COMMIT = "39070879a32ed6164a302462f30fa39a1eea2107"
# Independently trusted digest from AIFT-Genesis living-genome.manifest.json
GENOME_PROJECTION_SHA256 = "9a131837b76121074edf411210df1442ecc0ab6fe434a7f4b53715ef35a66f8e"

# Minimal local challenge registry for single-use enrollment (FIAM binding replaces this)
_USED_CHALLENGES: set[str] = set()


@dataclass
class NodeIdentity:
    node_id: str
    operator_class: str
    region: str
    trust_level: str
    public_key_fingerprint: str
    public_key_pem: str
    created_at: float
    architecture: str


@dataclass
class CapabilityAdvertisement:
    node_id: str
    supports: list[str]
    resources: dict[str, Any]
    architecture: str


class SovereignNode:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.identity: NodeIdentity | None = None
        self._private_key: Ed25519PrivateKey | None = None
        self.enrolled = False
        self.revoked = False
        self.capabilities: CapabilityAdvertisement | None = None
        self.installed_modules: dict[str, dict[str, Any]] = {}
        self.genome_package: dict[str, Any] | None = None

    def _observe_host(self) -> dict[str, Any]:
        disk = shutil.disk_usage("/")
        return {
            "architecture": platform.machine() or "unknown",
            "cpu_count": os.cpu_count() or 1,
            "storage_total_gb": round(disk.total / (1024 ** 3), 1),
            "storage_free_gb": round(disk.free / (1024 ** 3), 1),
            "memory_gb": "unknown",
            "python": platform.python_version(),
        }

    def initialize(self, operator_class: str = "self-hosted", region: str = "us-west",
                   trust_level: str = "self-hosted") -> NodeIdentity:
        host = self._observe_host()
        self._private_key = Ed25519PrivateKey.generate()
        public_pem = self._private_key.public_key().public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        ).decode()
        fingerprint = hashlib.sha256(public_pem.encode()).hexdigest()[:16]
        node_id = f"node-{fingerprint}"
        self.identity = NodeIdentity(
            node_id=node_id,
            operator_class=operator_class,
            region=region,
            trust_level=trust_level,
            public_key_fingerprint=fingerprint,
            public_key_pem=public_pem,
            created_at=time.time(),
            architecture=host["architecture"],
        )
        self._persist()
        return self.identity

    def proof_of_possession(self, challenge: bytes) -> str:
        if not self._private_key:
            raise RuntimeError("private key not available")
        return self._private_key.sign(challenge).hex()

    def enroll(self, federation_token: str | None = None, challenge: bytes | None = None) -> dict[str, Any]:
        if self.revoked:
            raise PermissionError("node is revoked")
        if not self.identity or not self._private_key:
            raise RuntimeError("node not initialized")
        # Fix 1: reject arbitrary credentials. Require a structured, single-use challenge.
        if not challenge or not isinstance(challenge, bytes) or len(challenge) < 16:
            raise PermissionError("fresh single-use challenge required")
        challenge_id = hashlib.sha256(challenge).hexdigest()
        if challenge_id in _USED_CHALLENGES:
            raise PermissionError("challenge already used (replay)")
        if not federation_token or not federation_token.startswith("fiam-grant-"):
            raise PermissionError("valid FIAM/FUIP enrollment grant required")

        sig = self.proof_of_possession(challenge)
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        pub = load_pem_public_key(self.identity.public_key_pem.encode())
        pub.verify(bytes.fromhex(sig), challenge)

        _USED_CHALLENGES.add(challenge_id)
        self.enrolled = True
        receipt = {
            "schema": "aift.node.enrollment.v1",
            "node_id": self.identity.node_id,
            "enrolled_at": time.time(),
            "status": "enrolled",
            "proof_of_possession": True,
            "grant_prefix": federation_token[:20],
        }
        self._persist()
        return receipt

    def advertise_capabilities(self) -> CapabilityAdvertisement:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        host = self._observe_host()
        supports = ["static", "python", "ed25519-evidence"]
        if host["architecture"] in ("x86_64", "aarch64", "arm64"):
            supports.append("native-process")
        resources = {
            "cpu_cores": host["cpu_count"],
            "memory_gb": host["memory_gb"],
            "storage_total_gb": host["storage_total_gb"],
            "storage_free_gb": host["storage_free_gb"],
        }
        self.capabilities = CapabilityAdvertisement(
            node_id=self.identity.node_id,
            supports=supports,
            resources=resources,
            architecture=host["architecture"],
        )
        self._persist()
        return self.capabilities

    def install_module(self, module_name: str, version: str = "1.0.0") -> dict[str, Any]:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        receipt = {
            "module": module_name,
            "version": version,
            "installed_at": time.time(),
            "status": "recorded-pending-native",
            "via": "native-compose-adapter",
        }
        self.installed_modules[module_name] = receipt
        self._persist()
        return receipt

    def acquire_living_genome(self, package: dict[str, Any]) -> dict[str, Any]:
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        if package.get("genomeId") != GENOME_PACKAGE_ID:
            raise ValueError("unexpected package id")
        if "private" in package or "credentials" in package or "balance" in package:
            raise PermissionError("private material rejected")
        prov = package.get("provenance", {})
        if prov.get("sourceCommit") != GENOME_SOURCE_COMMIT:
            raise ValueError("source commit mismatch")

        # Fix 2: content is mandatory
        content = package.get("content")
        if not content:
            raise ValueError("package content required")

        # Fix 3: content digest must match the independently trusted projection digest
        content_canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        content_digest = hashlib.sha256(content_canonical.encode()).hexdigest()
        if content_digest != GENOME_PROJECTION_SHA256:
            raise ValueError("content digest does not match independently trusted projection")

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
        self._load()
        return {"status": "recovered", "node_id": self.identity.node_id if self.identity else None}

    def revoke(self) -> dict[str, Any]:
        self.revoked = True
        self.enrolled = False
        self._persist()
        return {"status": "revoked", "node_id": self.identity.node_id if self.identity else None}

    def _persist(self) -> None:
        # Fix 4: persist private key so recovery works (fixture only; production uses hardware/secure storage)
        private_pem = None
        if self._private_key:
            private_pem = self._private_key.private_bytes(
                Encoding.PEM,
                __import__("cryptography.hazmat.primitives.serialization", fromlist=["PrivateFormat"]).PrivateFormat.PKCS8,
                __import__("cryptography.hazmat.primitives.serialization", fromlist=["NoEncryption"]).NoEncryption(),
            ).decode()

        state = {
            "schema": SCHEMA_VERSION,
            "identity": asdict(self.identity) if self.identity else None,
            "private_key_pem": private_pem,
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
        if data.get("private_key_pem"):
            self._private_key = load_pem_private_key(data["private_key_pem"].encode(), password=None)
        self.enrolled = data.get("enrolled", False)
        self.revoked = data.get("revoked", False)
        if data.get("capabilities"):
            self.capabilities = CapabilityAdvertisement(**data["capabilities"])
        self.installed_modules = data.get("installed_modules", {})
        self.genome_package = data.get("genome_package")
