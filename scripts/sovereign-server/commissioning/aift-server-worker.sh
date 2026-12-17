#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
REPO="$HOME/AIFT-Federation/repos/AIFT-OS"
ROOT="$HOME/.local/state/aift-server-worker"
KEY="$HOME/downloads/aift-federation-automation.2026-11-21.private-key.pem"
SHA=9404b94421bed0de080f5cb800fd4fe05e86124d
printf '========== WORKER COMMISSIONING ==========\n'
export GIT_OPTIONAL_LOCKS=0 GIT_LFS_SKIP_SMUDGE=1
cd "$REPO"
[[ "$(git rev-parse HEAD)" == "$SHA" ]] || { echo 'Source revision changed; review before proceeding.'; exit 2; }
[[ -z "$(git status --porcelain)" ]] || { echo 'Canonical checkout is not clean.'; exit 2; }
python3 -B - "$ROOT" "$KEY" "$SHA" <<'PY'
import http.client, json, os, secrets, socket, stat, subprocess, sys, time
from pathlib import Path
from federation_automation.core import App, Queue, APP_ID, OWNER
from federation_automation.receipts import Ledger
root, key = map(Path, sys.argv[1:3])
sha = sys.argv[3]
port = 18787
info = key.lstat()
assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.getuid(), 'Unsafe App key file'
if root.exists() or root.is_symlink():
    sys.exit(f'Existing worker state preserved: {root}. Inspect before restarting.')
with socket.socket() as sock:
    sock.bind(('127.0.0.1', port))
meta, install = App(str(key)).identify()
assert meta['id'] == APP_ID == 5861093 and not install.get('suspended_at')
print('App authentication: PASS', flush=True)
root.mkdir(mode=0o700, parents=True, exist_ok=False)
(root / 'tmp').mkdir(mode=0o700)
db = root / 'jobs.sqlite3'
secret = root / 'local-webhook.secret'
fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(secrets.token_hex(32) + '\n')
env = {k: os.environ[k] for k in ('PATH','HOME','PREFIX','LD_PRELOAD','LD_LIBRARY_PATH','ANDROID_ROOT','ANDROID_DATA','SSL_CERT_FILE','OPENSSL_CONF','OPENSSL_MODULES') if k in os.environ}
env.update(LANG='C.UTF-8', TMPDIR=str(root/'tmp'), AIFT_APP_PRIVATE_KEY_FILE=str(key), AIFT_WEBHOOK_SECRET_FILE=str(secret), AIFT_WORKER_ID='sacramento-node-001-worker')
queue = Queue(str(db))
ledger = Ledger(str(db))
queue.set('paused', '1')
queue.set('last_scheduled', time.time())
process = None
passed = False

def request(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request(method, path, body, headers or {})
        res = conn.getresponse()
        return res.status, json.loads(res.read(2*1024*1024))
    finally:
        conn.close()

try:
    with (root/'worker.log').open('a') as log:
        process = subprocess.Popen([sys.executable, '-B', '-m', 'federation_automation.service', '--db', str(db), '--port', str(port), '--audit-interval', '3600', '--job-timeout', '300', 'run'], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    (root/'worker-pid.txt').write_text(str(process.pid)+'\n')
    for _ in range(60):
        assert process.poll() is None, 'Worker exited during startup'
        try:
            code, data = request('GET', '/healthz')
            if code == 200 and data.get('service') == 'aift-automation' and data['status']['paused'] is True:
                break
        except (OSError, ValueError, http.client.HTTPException):
            pass
        time.sleep(1)
    else:
        raise RuntimeError('Worker health not verified')
    print('Daemon startup: PASS', flush=True)
    code, _ = request('POST', '/webhook', b'{}', {'X-Hub-Signature-256':'sha256=invalid'})
    assert code == 401, 'Invalid webhook was not rejected'
    print('Invalid webhook rejection: PASS', flush=True)
    job_id = 'manual:commissioning:' + str(time.time_ns())
    repo = OWNER + '/VPS'
    assert queue.enqueue(job_id, 'audit', {'repo':repo})
    queue.set('paused','0')
    print('Read-only VPS audit enqueued:', job_id, flush=True)
    deadline = time.monotonic() + 330
    while time.monotonic() < deadline:
        assert process.poll() is None, 'Worker exited during audit'
        result = next((r for r in queue.recent(10) if r['id'] == job_id), None)
        if result and result['state'] in ('done','retry','dead'):
            queue.set('paused','1')
            break
        time.sleep(2)
    else:
        raise RuntimeError('Audit deadline exceeded')
    assert result['state'] == 'done', f"Audit state: {result['state']}"
    outcome = result['result']
    assert outcome['repo'] == repo and outcome['audit_status'] == 'bounded_scan'
    row = ledger.db.execute('SELECT classification, verdict, credit, digest FROM receipts WHERE execution_id = ?', (job_id+':attempt-1',)).fetchone()
    assert row is not None
    classification, verdict, credit, digest = row
    assert classification == 'PASS' and verdict == 'ACCEPTED' and credit == 0
    assert ledger.verify_chain()
    code, data = request('GET','/healthz')
    assert code == 200 and data['status']['paused'] is True and process.poll() is None
    summary = {'status':'PASS','worker_pid':process.pid,'worker_source':sha,'console':f'http://127.0.0.1:{port}/','job_id':job_id,'job_state':result['state'],'repository':repo,'coverage_complete':outcome.get('coverage_complete'),'receipt_digest':digest,'receipt_chain_valid':True,'completion_credit':False,'queue_paused':True,'daemon_running':True,'repository_writes_enabled':False,'external_providers_enabled':False}
    (root/'commissioning.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps(summary,indent=2),flush=True)
    passed = True
finally:
    try:
        queue.set('paused','1')
    finally:
        ledger.db.close()
        queue.db.close()
        if not passed and process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    print('Private evidence:', root, flush=True)
    if not passed:
        print('Commissioning incomplete; inspect worker.log. State preserved.',flush=True)
print('Worker remains running with queue paused.',flush=True)
PY
printf '========== SOURCE INTEGRITY ==========\n'
git status --short --branch
[[ -z "$(git status --porcelain)" ]]
