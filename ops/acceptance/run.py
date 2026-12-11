#!/usr/bin/env python3
"""Run every Federation native acceptance suite and print a machine-readable summary."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SUITES = [
    ("cortex-origin", ROOT / "ops" / "cortex" / "test_serve.py"),
    ("cortex-promotion", ROOT / "ops" / "cortex" / "test_promote.py"),
    ("gateway", ROOT / "ops" / "gateway" / "test_gateway.py"),
    ("object-storage", ROOT / "ops" / "storage" / "test_objects.py"),
    ("release-ingest", ROOT / "ops" / "artifacts" / "test_ingest.py"),
]


def run_suite(name: str, path: Path, env: dict | None = None) -> dict:
    import os

    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    # Make sibling modules importable (serve, promote, test_objects).
    import os

    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    loader = unittest.TestLoader()
    module = __import__(path.stem, globals(), locals(), ["-"])
    suite = loader.loadTestsFromModule(module)
    result = unittest.TextTestRunner(verbosity=0, stream=sys.stderr).run(suite)
    return {"suite": name, "tests": result.testsRun, "failures": len(result.failures),
            "errors": len(result.errors), "skipped": len(result.skipped),
            "ok": result.wasSuccessful()}


def main() -> int:
    env = {}
    stage = None
    import os

    candidate = os.environ.get("AIFT_CORTEX_STAGE")
    if candidate and Path(candidate).is_dir():
        env["AIFT_CORTEX_STAGE"] = candidate
        env["AIFT_CORTEX_COMMIT"] = os.environ.get(
            "AIFT_CORTEX_COMMIT", "72f3f92ad3aa05afae06e1c7c4a1cb4b5134d1ae")
    results = []
    for name, path in SUITES:
        if not path.exists():
            results.append({"suite": name, "tests": 0, "failures": 0, "errors": 0,
                            "skipped": 0, "ok": False, "note": "missing"})
            continue
        if name == "cortex-origin" and "AIFT_CORTEX_STAGE" not in env:
            # Still run the hermetic suite; the real-bundle case skips explicitly.
            pass
        results.append(run_suite(name, path, env))
    print(json.dumps({"suites": results,
                     "all_ok": all(r["ok"] for r in results)}, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())