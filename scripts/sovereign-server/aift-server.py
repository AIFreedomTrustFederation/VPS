#!/usr/bin/env python3
"""V25 local commissioning adapter; not a general server installer."""
import argparse
import hashlib
import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

DASHBOARD_SHA = 'ebc2ff6654a8c9c662bb40aafb264bc622b12ff2'
CONTROLLER_SHA256 = '34e37fb12351f2d5dd50fa26ed6b5ae63298585786c403ee41c3578246097458'


def report(data, code=0):
    print(json.dumps(data, indent=2))
    return code


def probe(port, path):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        conn.request('GET', path)
        res = conn.getresponse()
        if res.status != 200:
            return None
        raw = res.read(262145)
        if len(raw) > 262144:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def status():
    dashboard = probe(3000, '/api/health') or {}
    worker = probe(18787, '/healthz') or {}
    details = worker.get('status')
    paused = details.get('paused') if isinstance(details, dict) else None
    dashboard_ok = dashboard.get('ok') is True and dashboard.get('commit') == DASHBOARD_SHA
    worker_ok = worker.get('service') == 'aift-automation' and isinstance(paused, bool)
    return report({'scope': 'commissioned loopback endpoints only',
                   'dashboard': {'healthy': dashboard_ok, 'expected_source': DASHBOARD_SHA},
                   'worker': {'healthy': worker_ok, 'queue_paused': paused if worker_ok else None},
                   'inference_verified': False, 'public_access_verified': False,
                   'status': 'PASS' if dashboard_ok and worker_ok else 'DEGRADED'},
                  0 if dashboard_ok and worker_ok else 1)


def storage():
    usage = shutil.disk_usage(Path.home())
    return report({'scope': 'home filesystem capacity, not a duplicate inventory',
                   'total_bytes': usage.total, 'used_bytes': usage.used,
                   'free_bytes': usage.free, 'files_deleted': False})


def doctor():
    root = Path.home()/'.local/share/aift-server'
    commands = {name: shutil.which(name) is not None for name in ('python3', 'git', 'gh', 'node')}
    present = root.is_dir() and not root.is_symlink()
    report({'scope': 'local prerequisites', 'commands': commands,
            'server_root_present': present, 'files_modified': False})
    storage()
    return 0 if present and all(commands.values()) else 1


def dashboard_action(action):
    path = Path.home()/'aift-tools/aift-server-control.py'
    if path.parent.is_symlink():
        raise ValueError('unsafe controller directory')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536:
            raise ValueError('unsafe controller')
        raw = stream.read(65537)
    if hashlib.sha256(raw).hexdigest() != CONTROLLER_SHA256:
        raise ValueError('installed controller differs from reviewed commissioning source')
    # The existing controller uses its own absolute path for detached startup.
    # Owner-controlled directory; do not edit it concurrently with this command.
    if path.is_symlink() or path.read_bytes() != raw:
        raise ValueError('controller changed')
    return subprocess.run([sys.executable, '-B', str(path), action], check=False).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    for name in ('status', 'doctor', 'storage', 'install', 'sync', 'update', 'backup', 'restore', 'recover', 'nodes', 'verify'):
        subs.add_parser(name)
    for name in ('start', 'stop'):
        p = subs.add_parser(name)
        p.add_argument('--component', choices=['dashboard'], required=True)
        p.add_argument('--confirm', action='store_true', required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == 'status':
            return status()
        if args.action == 'doctor':
            return doctor()
        if args.action == 'storage':
            return storage()
        if args.action in ('start', 'stop'):
            return dashboard_action(args.action)
        return report({'status': 'NOT_IMPLEMENTED', 'action': args.action,
                       'reason': 'general lifecycle integration is not yet accepted',
                       'files_modified': False}, 2)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return report({'status': 'BLOCKED', 'reason': type(exc).__name__}, 2)


if __name__ == '__main__':
    raise SystemExit(main())
