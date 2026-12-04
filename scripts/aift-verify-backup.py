#!/usr/bin/env python3
"""Read-only verification of a V22 local server backup; not a restore operation."""
import argparse
import hashlib
import json
import re
import sqlite3
from pathlib import Path, PurePosixPath


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def member(root, name):
    if not isinstance(name, str) or not name or '\\' in name:
        raise ValueError('invalid manifest path')
    rel = PurePosixPath(name)
    if rel.is_absolute() or '..' in rel.parts or rel.as_posix() != name:
        raise ValueError('unsafe manifest path')
    path = root
    for part in rel.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('symlink in backup')
    if not path.is_file():
        raise ValueError('backup member missing')
    return path


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def verify(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError('backup directory missing or unsafe')
    manifest = json.loads(member(root, 'SHA256.json').read_text(), object_pairs_hook=unique)
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError('empty or invalid manifest')
    for name, expected in manifest.items():
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValueError('invalid manifest digest')
        if digest(member(root, name)) != expected:
            raise ValueError('backup digest mismatch')
    if not {'jobs.sqlite3', 'native-registry/sites.json'} <= manifest.keys():
        raise ValueError('required backup members missing')
    # Reject unexpected files, including WAL/SHM sidecars. The original V22
    # backup adds acceptance.json after the manifest; it is not hash-verified.
    found = set()
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('symlink in backup')
        if path.is_file():
            found.add(path.relative_to(root).as_posix())
    if found - manifest.keys() - {'SHA256.json', 'acceptance.json'}:
        raise ValueError('unexpected backup member')
    if {'jobs.sqlite3-wal', 'jobs.sqlite3-shm', 'jobs.sqlite3-journal'} & found:
        raise ValueError('SQLite sidecar present; offline verification refused')
    db = member(root, 'jobs.sqlite3').resolve()
    with sqlite3.connect(db.as_uri() + '?mode=ro&immutable=1', uri=True) as conn:
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity check failed')
        jobs = conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        receipts = conn.execute('SELECT COUNT(*) FROM receipts').fetchone()[0]
    return {'status': 'PASS', 'manifest_members_verified': len(manifest),
            'jobs': jobs, 'receipts': receipts, 'sqlite_integrity': True,
            'receipt_chain_verified': False, 'manifest_authenticated': False,
            'restore_executed': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backup', type=Path)
    args = parser.parse_args()
    try:
        result = verify(args.backup)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({'status': 'FAIL', 'reason': type(exc).__name__}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
