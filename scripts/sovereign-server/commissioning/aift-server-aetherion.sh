#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
RUNTIME="$HOME/AIFT-Federation/repos/AIFT-Runtime"
OS="$HOME/AIFT-Federation/repos/AIFT-OS"
MANAGED="$HOME/AIFT/acceptance/46297504147/managed-aetherion"
OUT="$HOME/.local/share/aift-server/evidence/aetherion-$(date -u +%Y%m%dT%H%M%SZ)"
RSHA=bc42fa220db4a4dfce798dccea6b09f6ac2a1177
OSHA=9404b94421bed0de080f5cb800fd4fe05e86124d
export GIT_OPTIONAL_LOCKS=0 GIT_LFS_SKIP_SMUDGE=1
for pair in "$RUNTIME:$RSHA" "$OS:$OSHA"; do
    repo="${pair%:*}"; sha="${pair##*:}"
    [[ "$(git -C "$repo" rev-parse HEAD)" == "$sha" ]] || { echo "Source revision changed: $repo"; exit 2; }
    [[ -z "$(git -C "$repo" status --porcelain)" ]] || { echo "Local changes present: $repo"; exit 2; }
done
mkdir -p "$OUT"
[[ -d "$MANAGED" ]] || { echo "Existing managed runtime missing: $MANAGED"; exit 2; }
echo '========== MANAGED AETHERION RECOVERY =========='
ENV=(env -i HOME="$HOME" PATH="$PATH" PREFIX="${PREFIX:-/usr}" LANG=C.UTF-8 PYTHONPATH="$RUNTIME/runtime/bootstrap:$OS" PYTHONDONTWRITEBYTECODE=1)
for name in LD_PRELOAD LD_LIBRARY_PATH ANDROID_ROOT ANDROID_DATA SSL_CERT_FILE TERMUX_VERSION TMPDIR; do
    if [[ -v "$name" ]]; then ENV+=("$name=${!name}"); fi
done
"${ENV[@]}" python3 -B - "$MANAGED" "$OUT" "$RSHA" "$OSHA" <<'PY'
import json, os, stat, sys, subprocess, time
from pathlib import Path
from urllib.request import build_opener, ProxyHandler
from urllib.error import HTTPError
from aetherion_bootstrap import install, service
from federation_automation.providers import AetherionLocal, NoRedirects

home, out = map(Path, sys.argv[1:3])
layout = install.Layout(home)
cur = install.read_state(layout).get('current')
if not cur:
    raise SystemExit('BLOCKED: no installed managed slot; no download attempted')
key = layout.upstream_key
info = key.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600, 'Unsafe existing inference key'
model = Path(cur['model_path'])
binary = Path(cur['runtime_bin'])
assert model.is_file() and binary.is_file() and os.access(binary, os.X_OK), 'Existing model or runtime missing'
assert model.resolve().is_relative_to(layout.models.resolve()) and binary.resolve().is_relative_to(layout.runtimes.resolve()), 'Unexpected installed slot paths'
assert cur['model_sha256'] == '74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db', 'Managed model differs from prior accepted slot'
print('Existing installed slot and private key: PRESENT', flush=True)
port = 18080
if service.port_free(port):
    print('Starting managed runtime with existing admission checks...', flush=True)
    with (out/'startup.json').open('w') as log, (out/'startup.stderr').open('w') as err:
        result = subprocess.run([sys.executable, '-B', '-m', 'aetherion_bootstrap', '--home', str(home), 'start', '--upstream-port', str(port), '--threads', '2', '--skip-selftest'], stdout=log, stderr=err)
    if result.returncode:
        try:
            details=json.loads((out/'startup.json').read_text())
            print('BLOCKED:', details.get('reason', 'runtime admission or startup failed'))
        except (ValueError, OSError):
            print('BLOCKED: runtime startup failed')
        print('Evidence:', out)
        raise SystemExit(3)
    print('Canonical runtime startup: PASS', flush=True)
else:
    record = layout.run / 'llama-server.pid'
    if not service.owned_process_alive(record):
        raise SystemExit('BLOCKED: port 18080 occupied by an unverified process; no changes made')
    rec=json.loads(record.read_text())
    if rec.get('port') != port or Path(rec['binary']).resolve() != binary.resolve():
        raise SystemExit('BLOCKED: existing runtime identity mismatch')
    print('Existing managed process verified; no restart', flush=True)

# Literal loopback, no proxy and no redirects. Never send credentials to legacy ports.
opener=build_opener(ProxyHandler({}), NoRedirects())
url='http://127.0.0.1:18080'
try:
    with opener.open(url+'/v1/models', timeout=5) as resp:
        raise SystemExit('BLOCKED: unauthenticated model list accepted')
except HTTPError as exc:
    if exc.code not in (401,403):
        raise SystemExit(f'BLOCKED: unexpected unauthenticated status {exc.code}')
print('Unauthenticated model access rejected: PASS', flush=True)
provider=AetherionLocal(str(key), endpoint=url, model='aetherion', timeout=120, opener=opener)
assert provider.health()['ready'], 'Managed inference not ready'
print('Worker-compatible provider health: PASS', flush=True)
start=time.monotonic()
reply=provider.complete('Reply briefly: what is 2 + 2?', max_tokens=24)
assert reply['executed'] and reply['content'].strip(), 'No generated content'
summary={'status':'PASS','node':'sacramento-node-001','runtime_source':sys.argv[3], 'worker_source':sys.argv[4], 'endpoint':url, 'provider':reply['provider'], 'model':reply['model'], 'generation_observed':True, 'request_sha256':reply['request_sha256'], 'response_sha256':reply['response_sha256'], 'elapsed_seconds':round(time.monotonic()-start,2), 'sample_response':reply['content'][:300], 'external_providers_enabled':False, 'worker_daemon_provider_configured':False, 'repository_writes_enabled':False}
(out/'inference.json').write_text(json.dumps(summary,indent=2)+'\n')
print(json.dumps(summary,indent=2))
print('Evidence:',out)
PY
