#!/usr/bin/env python3
"""Turn on the Hermes Webapp on 127.0.0.1:<port> and trust the tunnel hostname.

Edits only the top-level "webapp:" block of the default Hermes home's
config.yaml and keeps every other line. webapp.public_url makes Hermes accept
requests whose Host header is the tunnel hostname; Hermes then requires its own
sign-in for those requests, on top of Cloudflare Access. Idempotent.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

KEYS = ("enabled", "host", "port", "public_url")


def render(values: dict[str, str]) -> list[str]:
    return [f"  {k}: {values[k]}\n" for k in KEYS]


def update(text: str, host: str, port: int) -> str:
    want = {
        "enabled": "true",
        "host": "127.0.0.1",
        "port": str(port),
        "public_url": f"https://{host}",
    }
    lines = text.splitlines(keepends=True)
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^webapp:\s*(#.*)?$", line):
            start = i
            break
        if re.match(r"^webapp:\s*\S", line):
            raise SystemExit("BLOCKED: webapp: in config.yaml is not a block mapping; fix it by hand")
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        return "".join(lines + ["webapp:\n"] + render(want))
    end = start + 1
    while end < len(lines) and (lines[end].startswith((" ", "\t")) or lines[end].strip() == "" or lines[end].lstrip().startswith("#")):
        if lines[end].strip() == "" and end + 1 < len(lines) and not lines[end + 1].startswith((" ", "\t")):
            break
        end += 1
    block = lines[start + 1:end]
    # Use the block's own child indentation (2, 4, tab...), not an assumed one.
    indent = "  "
    for line in block:
        m = re.match(r"^([ \t]+)[^\s#]", line)
        if m:
            indent = m.group(1)
            break
    seen = set()
    out = []
    for line in block:
        m = re.match(r"^([ \t]+)([A-Za-z_]+):", line)
        if m and m.group(2) in want and m.group(1) == indent:
            key = m.group(2)
            if key in seen:
                continue
            seen.add(key)
            out.append(f"{m.group(1)}{key}: {want[key]}\n")
        else:
            out.append(line)
    missing = [k for k in KEYS if k not in seen]
    # Insert missing keys right after "webapp:".
    out = [f"{indent}{k}: {want[k]}\n" for k in missing] + out
    return "".join(lines[:start + 1] + out + lines[end:])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=9120)
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9.-]+", a.host):
        print("BLOCKED: bad host", file=sys.stderr)
        return 2
    path = Path(a.config)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    new = update(old, a.host, a.port)
    if new == old:
        print(f"[mysterion] Webapp already configured in {path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".aift-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    print(f"[mysterion] Webapp set to 127.0.0.1:{a.port} for https://{a.host} in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
