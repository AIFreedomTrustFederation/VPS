"""
AIFT Universal Node Distribution — V87 lifecycle restoration.

Fixes the V86 fresh-node initialization regression: a clean first initialize
now produces an initialized-but-unenrolled state that permits authorized enrollment.
Missing or previously established state still fails closed.

Recovered artifacts are re-verified against the trusted digest before return.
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
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key, PrivateFormat, NoEncryption

SCHEMA_VERSION = "aift.node.v1.7"
GENOME_PACKAGE_ID = "aift.living-genome"
GENOME_SOURCE_COMMIT = "39070879a32ed6164a302462f30fa39a1eea2107"
GENOME_PROJECTION_SHA256 = "9a131837b76121074edf411210df1442ecc0ab6fe434a7f4b53715ef35a66f8e"


def _default_grant_verifier(token: str, node_id: str) -> bool:
    """Replace with actual FIAM/FUIP Identity Center verification."""
    return False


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
    def __init__(self, state_dir: Path, grant_verifier: Callable[[str, str], bool] | None = None):
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.grant_verifier = grant_verifier or _default_grant_verifier
        self.identity: NodeIdentity | None = None
        self._private_key: Ed25519PrivateKey | None = None
        self.enrolled = False
        self.revoked = False
        self.capabilities: CapabilityAdvertisement | None = None
        self.installed_modules: dict[str, dict[str, Any]] = {}
        self.genome_package: dict[str, Any] | None = None
        self._used_challenges: set[str] = set()
        self._artifact_bytes: bytes | None = None

    def _key_path(self) -> Path:
        return self.state_dir / "node-key.pem"

    def _artifact_path(self) -> Path:
        return self.state_dir / "living-genome.artifact"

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
        # Idempotent for existing identity; clean first init produces unenrolled state
        state_path = self.state_dir / "node-state.json"
        if state_path.exists():
            self._load()
            if self.identity is not None:
                return self.identity
            # Corrupt or incomplete established state → fail closed
            raise RuntimeError("recovery required or corrupt state")

        # Clean first initialization
        self.enrolled = False
        self.revoked = False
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

    def _reload_authority(self) -> None:
        """Fail closed if durable state is missing after it was established."""
        state_path = self.state_dir / "node-state.json"
        if not state_path.exists():
            # Only fail closed if we previously had identity in memory or this is a post-init op
            if self.identity is not None:
                self.enrolled = False
                self.revoked = True
            return
        self._load()

    def enroll(self, federation_token: str | None = None, challenge: bytes | None = None) -> dict[str, Any]:
        self._reload_authority()
        if self.revoked:
            raise PermissionError("node is revoked")
        if not self.identity or not self._private_key:
            raise RuntimeError("node not initialized")
        if not challenge or not isinstance(challenge, bytes) or len(challenge) < 16:
            raise PermissionError("fresh single-use challenge required")
        challenge_id = hashlib.sha256(challenge).hexdigest()
        if challenge_id in self._used_challenges:
            raise PermissionError("challenge already used (replay)")
        if not federation_token or not self.grant_verifier(federation_token, self.identity.node_id):
            raise PermissionError("valid issued FIAM/FUIP grant required")

        sig = self.proof_of_possession(challenge)
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        pub = load_pem_public_key(self.identity.public_key_pem.encode())
        pub.verify(bytes.fromhex(sig), challenge)

        self._used_challenges.add(challenge_id)
        self.enrolled = True
        receipt = {
            "schema": "aift.node.enrollment.v1",
            "node_id": self.identity.node_id,
            "enrolled_at": time.time(),
            "status": "enrolled",
            "proof_of_possession": True,
        }
        self._persist()
        return receipt

    def advertise_capabilities(self) -> CapabilityAdvertisement:
        self._reload_authority()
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
        self._reload_authority()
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

    def acquire_living_genome(self, artifact_bytes: bytes, package_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        self._reload_authority()
        if not self.enrolled or self.revoked:
            raise PermissionError("enrollment required")
        digest = hashlib.sha256(artifact_bytes).hexdigest()
        if digest != GENOME_PROJECTION_SHA256:
            raise ValueError("artifact digest does not match independently trusted projection")
        try:
            package = json.loads(artifact_bytes)
        except json.JSONDecodeError:
            raise ValueError("invalid artifact")
        if package.get("kind") != "aift-flight-paper-projection" and package.get("genomeId") != GENOME_PACKAGE_ID:
            raise ValueError("unexpected package")
        if "private" in package or "credentials" in package or "balance" in package:
            raise PermissionError("private material rejected")

        self._artifact_bytes = artifact_bytes
        self._artifact_path().write_bytes(artifact_bytes)
        os.chmod(self._artifact_path(), 0o600)

        self.genome_package = {
            "verified_digest": digest,
            "installed_at": time.time(),
            "pinned_source_commit": GENOME_SOURCE_COMMIT,
            "source_bytes_length": len(artifact_bytes),
            "artifact_path": str(self._artifact_path().name),
        }
        self._persist()
        return {"status": "installed", "package_id": GENOME_PACKAGE_ID, "digest": digest}

    def recover_living_genome(self) -> bytes | None:
        """Return verified artifact bytes. Re-checks integrity against trusted digest."""
        self._reload_authority()
        data = None
        if self._artifact_path().exists():
            data = self._artifact_path().read_bytes()
        elif self._artifact_bytes:
            data = self._artifact_bytes
        if data is None:
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest != GENOME_PROJECTION_SHA256:
            raise ValueError("recovered artifact failed integrity check")
        return data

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
        if self._private_key:
            key_path = self._key_path()
            pem = self._private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
            key_path.write_bytes(pem)
            os.chmod(key_path, 0o600)

        state = {
            "schema": SCHEMA_VERSION,
            "identity": asdict(self.identity) if self.identity else None,
            "enrolled": self.enrolled,
            "revoked": self.revoked,
            "used_challenges": list(self._used_challenges),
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
            # Do not force revoked on a completely clean directory
            return
        data = json.loads(path.read_text())
        if data.get("identity"):
            self.identity = NodeIdentity(**data["identity"])
        key_path = self._key_path()
        if key_path.exists():
            self._private_key = load_pem_private_key(key_path.read_bytes(), password=None)
        self.enrolled = data.get("enrolled", False)
        self.revoked = data.get("revoked", False)
        self._used_challenges = set(data.get("used_challenges", []))
        if data.get("capabilities"):
            self.capabilities = CapabilityAdvertisement(**data["capabilities"])
        self.installed_modules = data.get("installed_modules", {})
        self.genome_package = data.get("genome_package")
        if self._artifact_path().exists():
            self._artifact_bytes = self._artifact_path().read_bytes()
