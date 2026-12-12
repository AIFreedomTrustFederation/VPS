#!/usr/bin/env python3
"""Generate the Federation Compose module set from the implemented native units.

The native profiles remain the execution path when Docker is unavailable. This
generator emits a Compose file (JSON is valid YAML) with dependency ordering,
health checks, resource limits, restart policy and graceful shutdown. Images
and secrets are supplied by the environment so this file never embeds
credentials.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

HEALTHY = {"condition": "service_healthy"}


def service(name: str, command: list[str], *, image: str, volumes: list[str],
            ports: list[str] | None = None, depends: dict | None = None,
            profiles: list[str] | None = None, healthcheck: list[str] | None = None,
            environment: dict | None = None) -> dict:
    out = {
        "image": image,
        "command": command,
        "init": True,
        "restart": "unless-stopped",
        "stop_grace_period": "20s",
        "mem_limit": "1g",
        "cpus": 1.0,
        "read_only": True,
        "tmpfs": ["/tmp:rw,nosuid,nodev,noexec,size=64m"],
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "healthcheck": {
            "test": healthcheck or ["CMD", "python3", "-c",
                                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"],
            "interval": "10s",
            "timeout": "8s",
            "retries": 6,
            "start_period": "20s",
        },
        "volumes": volumes,
    }
    if ports:
        out["ports"] = ports
    if depends:
        out["depends_on"] = depends
    if profiles:
        out["profiles"] = profiles
    if environment:
        out["environment"] = environment
    return out


def build() -> dict:
    return {
        "name": "aift-sovereign-cloud",
        "services": {
            "kubo": service(
                "kubo",
                ["daemon", "--offline"],
                image="${AIFT_KUBO_IMAGE:-ipfs/kubo@sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b}",
                volumes=["kubo-data:/data/ipfs"],
                profiles=["storage", "production"],
                healthcheck=["CMD", "ipfs", "id"],
            ),
            "object-storage": service(
                "object-storage",
                ["python3", "ops/storage/objects.py",
                 "--root", "/data/objects",
                 "--node-id", "storage-1",
                 "--peers", "${AIFT_STORAGE_PEERS:-}",
                 "--tenants", "/config/tenants.json",
                 "--node-key-file", "/data/keys/node.key"]
                + (["--kubo-api", "http://kubo:5001"] if True else []),
                image="python:3.12-slim",
                volumes=[".:/workspace:ro",
                         "objects-data:/data/objects",
                         "keys:/data/keys",
                         "config:/config:ro"],
                ports=["127.0.0.1:8090:8090"],
                depends={"kubo": HEALTHY},
                profiles=["storage", "production"],
                healthcheck=["CMD", "python3", "-c",
                             "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=3)"],
                environment={"AIFT_PEER_TOKEN": "${AIFT_PEER_TOKEN:?set a peer token}"},
            ),
            "cortex-serve": service(
                "cortex-serve",
                ["python3", "ops/cortex/serve.py",
                 "--root", "/release",
                 "--bind", "0.0.0.0",
                 "--port", "8081",
                 "--expected-commit", "${AIFT_CORTEX_COMMIT:?set the accepted commit}",
                 "--expected-digest", "${AIFT_CORTEX_DIGEST:?set the verified root digest}",
                 "--app", "mysterion-cortex"],
                image="python:3.12-slim",
                volumes=[".:/workspace:ro", "releases:/release:ro"],
                ports=["127.0.0.1:8081:8081"],
                profiles=["application-hosting", "production", "development"],
                healthcheck=["CMD", "python3", "-c",
                             "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=3)"],
            ),
            "gateway": service(
                "gateway",
                ["python3", "ops/gateway/gateway.py",
                 "--config", "/config/gateway.json",
                 "--bind", "0.0.0.0",
                 "--port", "8080"],
                image="python:3.12-slim",
                volumes=[".:/workspace:ro", "config:/config:ro"],
                ports=["127.0.0.1:8080:8080"],
                depends={"cortex-serve": HEALTHY, "object-storage": HEALTHY},
                profiles=["gateway", "application-hosting", "production"],
                healthcheck=["CMD", "python3", "-c",
                             "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/gateway-healthz', timeout=3)"],
            ),
        },
        "volumes": {
            "kubo-data": {},
            "objects-data": {},
            "keys": {},
            "config": {},
            "releases": {},
        },
        "networks": {"internal": {}},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate the Federation Compose module set")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(build(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"event": "WROTE", "path": str(args.output),
                     "services": sorted(build()["services"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())