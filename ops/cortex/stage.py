#!/usr/bin/env python3
"""Stage a previously accepted Cortex static release; never changes live routing."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

REPO = 'AIFreedomTrustFederation/c-848263'
SHA = re.compile(r'[a-f0-9]{64}\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_FILES = 10000


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def regular(path, limit):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_size <= limit, 'unsafe file or size')
    with path.open('rb') as f:
        data = f.read(limit + 1)
    require(len(data) == st.st_size and len(data) <= limit, 'file changed or too large')
    return data


def stage(bundle, store, commit, report_hash):
    require(COMMIT.fullmatch(commit) and SHA.fullmatch(report_hash), 'invalid trusted identifiers')
    require(bundle.is_dir() and not bundle.is_symlink(), 'unsafe bundle root')
    require(store.is_dir() and not store.is_symlink(), 'unsafe staging root')
    require(not store.resolve().is_relative_to(bundle.resolve()) and
            not bundle.resolve().is_relative_to(store.resolve()), 'overlapping roots')
    raw = regular(bundle / 'preflight.json', 8 * 1024 * 1024)
    require(digest(raw) == report_hash, 'preflight digest mismatch')
    report = json.loads(raw)
    require(report.get('schema') == 'aift.public-artifact-preflight.v1' and
            report.get('passed') is True and report.get('errors') == [], 'preflight not accepted')
    require(regular(bundle / 'commit.txt', 128).decode().strip() == commit, 'commit mismatch')
    files = report['files']
    require(isinstance(files, list) and 0 < len(files) <= MAX_FILES, 'inventory size')
    expected = {}
    for f in files:
        name = f['path']
        require(isinstance(name, str) and not any(ord(c) < 32 or ord(c) == 127 for c in name)
                and '\\' not in name and ':' not in name and all(p not in ('', '.', '..')
                for p in name.split('/')), 'unsafe inventory path')
        require(name.casefold() not in expected and SHA.fullmatch(f['sha256']) and
                type(f['size']) is int and 0 <= f['size'] <= MAX_FILE, 'invalid inventory entry')
        expected[name.casefold()] = f
    require(sum(f['size'] for f in files) <= MAX_TOTAL, 'inventory exceeds quota')
    dist = bundle / 'dist'
    require(dist.is_dir() and not dist.is_symlink(), 'unsafe dist root')
    target = store / (commit + '-' + report_hash)
    require(not os.path.lexists(target), 'release already staged')
    temp = Path(tempfile.mkdtemp(prefix='.candidate-', dir=store))
    try:
        seen = set()
        for folder, dirs, names in os.walk(dist, followlinks=False):
            for d in dirs:
                require(stat.S_ISDIR((Path(folder) / d).lstat().st_mode), 'unsafe directory')
            for name in names:
                src = Path(folder) / name
                rel = src.relative_to(dist).as_posix()
                key = rel.casefold()
                f = expected.get(key)
                require(f is not None and f['path'] == rel and key not in seen, 'unexpected file')
                data = regular(src, MAX_FILE)
                require(len(data) == f['size'] and digest(data) == f['sha256'], 'file digest mismatch')
                dst = temp / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                seen.add(key)
        require(seen == set(expected), 'missing file')
        require(regular(temp / 'index.html', MAX_FILE), 'empty index')
        marker = json.loads(regular(temp / 'release-marker.json', 1024))
        require(marker == {'commit': commit, 'repository': REPO}, 'release marker mismatch')
        # A caller must serialize writes to the private store; never replace another release.
        require(not os.path.lexists(target), 'release already staged')
        temp.rename(target)
        return target
    finally:
        if temp.exists():
            shutil.rmtree(temp)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('bundle', type=Path)
    p.add_argument('store', type=Path)
    p.add_argument('commit')
    p.add_argument('trusted_preflight_sha256')
    a = p.parse_args()
    print(stage(a.bundle, a.store, a.commit, a.trusted_preflight_sha256))
