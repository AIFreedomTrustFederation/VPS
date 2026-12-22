#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$HOME/.local/share/aift-server"
SHA="ebc2ff6654a8c9c662bb40aafb264bc622b12ff2"

OUT="$ROOT/evidence/registration-$(date -u +%Y%m%dT%H%M%SZ)"

mkdir -p "$OUT"

python3 -B - "$ROOT" "$SHA" "$OUT" <<'PY'
import json
import os
import sys
import tempfile
import shutil
import urllib.request

from datetime import datetime, timezone
from pathlib import Path

root = Path(sys.argv[1])
sha = sys.argv[2]
out = Path(sys.argv[3])

base = "http://127.0.0.1:3000"

opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({})
)

def get(endpoint):
    with opener.open(
        base + endpoint, timeout=10
    ) as response:
        return json.load(response)

print("========== VERIFY RUNNING SERVER ==========")

health = get("/api/health")

assert health["commit"] == sha
assert health["ok"] is True

print("Running source: PASS")

now = datetime.now(timezone.utc).isoformat()

records = {
    "apps": {
        "apps": {
            "aift-dashboard": {
                "repo": "https://github.com/AIFreedomTrustFederation/VPS",
                "branch": "main",
                "framework": "nextjs",
                "status": "running",
                "port": 3000,
                "last_successful_release": sha
            }
        }
    },
    "nodes": {
        "nodes": {
            "sacramento-node-001": {
                "operator": "AI Freedom Trust Federation",
                "operator_class": "self-hosted",
                "status": "online",
                "trust_level": "local-observed",
                "cpu_cores": os.cpu_count(),
                "supports": ["node", "nextjs"],
                "disclosure": {
                    "public_node_identity": False,
                    "public_region": False
                }
            }
        }
    }
}

# Refuse to overwrite nonempty registries.

for name in records:
    path = root / "registry" / (name + ".yml")

    assert path.is_file()
    assert not path.is_symlink()

    if path.read_text().strip() != name + ": {}":
        raise SystemExit(
            "Registry already populated: " + name
        )

print("========== PRESERVE ORIGINAL REGISTRIES ==========")

for name, data in records.items():
    path = root / "registry" / (name + ".yml")

    shutil.copy2(path, out / path.name)

    fd, temp = tempfile.mkstemp(
        dir=path.parent,
        prefix=".registry-"
    )

    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())

    os.replace(temp, path)

print("========== VERIFY LIVE REGISTRY API ==========")

apps = get("/api/apps")
nodes = get("/api/nodes")

assert any(
    app["name"] == "aift-dashboard"
    and app["status"] == "running"
    for app in apps["apps"]
)

assert any(
    node["name"] == "sacramento-node-001"
    for node in nodes["nodes"]
)

summary = {
    "status": "PASS",
    "observed_at": now,
    "node": "sacramento-node-001",
    "dashboard_source": sha,
    "local_url": base,
    "application_registration": "PASS",
    "node_registration": "PASS",
    "public_exposure": False,
    "continuous_monitoring": False
}

(out / "registration.json").write_text(
    json.dumps(summary, indent=2)
)

print(json.dumps(summary, indent=2))

print("Registry backups:", out)

PY

echo "========== SERVER REGISTRATION COMPLETE =========="

df -h "$HOME"

