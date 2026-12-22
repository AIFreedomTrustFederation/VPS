#!/usr/bin/env python3
"""Real nginx reverse-proxy boundary tests; synthetic upstream, no production claims."""
import base64, hashlib, http.client, os, pathlib, shutil, socket, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[2]
hits = []
class Origin(BaseHTTPRequestHandler):
    def dispatch(self):
        hits.append((self.command, self.path, self.headers.get('Authorization'), self.headers.get('Host'), self.headers.get('X-Forwarded-Proto'), self.headers.get('X-Middleware-Subrequest')))
        self.send_response(503 if self.path == '/api/cloud-status' else 200)
        self.send_header('Cache-Control', 'public, max-age=3600')
        self.end_headers()
        if self.command != 'HEAD': self.wfile.write(b'fixture')
    do_GET = do_HEAD = do_POST = do_DELETE = dispatch
    def log_message(self, *_): pass

def main():
    nginx = shutil.which('nginx')
    assert nginx, 'nginx must be installed'
    origin = ThreadingHTTPServer(('127.0.0.1', 0), Origin)
    threading.Thread(target=origin.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as raw:
        tmp = pathlib.Path(raw)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
        # SHA is a test-only password fixture; production requires a strong hash.
        (tmp/'auth').write_text('operator:{SHA}'+base64.b64encode(hashlib.sha1(b'fixture-password').digest()).decode()+'\n')
        snippet = (ROOT/'ops/cloud/operator-preview.conf').read_text().replace('/etc/nginx/aift-cloud.htpasswd',str(tmp/'auth')).replace('127.0.0.1:3000',f'127.0.0.1:{origin.server_port}')
        (tmp/'preview.conf').write_text(snippet)
        cfg = tmp/'nginx.conf'
        cfg.write_text(f'worker_processes 1; pid {tmp}/nginx.pid; error_log {tmp}/error.log; events {{ worker_connections 64; }} http {{ access_log off; client_body_temp_path {tmp}/body; proxy_temp_path {tmp}/proxy; server {{ listen 127.0.0.1:{port}; include {tmp}/preview.conf; }} }}')
        subprocess.run([nginx,'-t','-c',str(cfg),'-p',str(tmp)],check=True)
        proc = subprocess.Popen([nginx,'-c',str(cfg),'-p',str(tmp),'-g','daemon off;'])
        auth = 'Basic '+base64.b64encode(b'operator:fixture-password').decode()
        def req(method,path,authorized=False,extra=None):
            conn = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
            try:
                headers = {'Authorization':auth} if authorized else {}
                headers.update(extra or {})
                conn.request(method,path,headers=headers)
                r=conn.getresponse(); body=r.read()
                assert r.getheader('Cache-Control') == 'no-store', (method,path,r.getheaders())
                return r.status,body
            finally: conn.close()
        try:
            for _ in range(50):
                try:
                    req('GET','/api/cloud-status'); break
                except OSError: time.sleep(.1)
            else: raise AssertionError('nginx did not start')
            cases = [
              ('GET','/api/cloud-status',False,503),
              ('HEAD','/api/cloud-status',False,503),
              ('POST','/api/cloud-status',False,403),
              ('GET','/cloud',False,401),
              ('GET','/login',False,401),
              ('GET','/cloud/federation',False,401),
              ('GET','/cloud/federation/callback',False,401),
              ('GET','/cloud/federation',True,200),
              ('POST','/cloud/federation',True,200),
              ('GET','/cloud/federation/callback',True,200),
              ('POST','/cloud/federation/callback',True,403),
              ('GET','/cloud/federation/extra',True,404),
              ('POST','/api/session',False,401),
              ('GET','/cloud',True,200),
              ('GET','/login',True,200),
              ('POST','/api/session',True,200),
              ('DELETE','/api/session',True,200),
              ('GET','/api/session',True,403),
              ('POST','/cloud',True,403),
              ('GET','/_next/static/example.js',False,401),
              ('GET','/_next/static/example.js',True,200),
              ('GET','/api/health',True,404),
              ('GET','/api/local-action-logs',True,404),
              ('POST','/api/workspaces/run-build',True,404),
              ('POST','/api/nodes/heartbeat',True,404),
              ('GET','/api/cloud-status/extra',False,404),
              ('GET','/cloud/../api/health',True,404),
              ('GET','/sw.js',True,404),
            ]
            for method,path,authorized,expected in cases:
                before=len(hits)
                actual,_=req(method,path,authorized)
                assert actual==expected,(method,path,expected,actual)
                if expected in (401,403,404): assert len(hits)==before,(method,path,'unexpected upstream')
                print('PASS',method,path,actual)
            assert req('GET','/cloud',True,{'X-Forwarded-Proto':'http','X-Forwarded-Host':'evil.invalid','X-Middleware-Subrequest':'spoof'})[0]==200
            assert hits[-1]==('GET','/cloud',None,'vps.aifreedomtrust.com','https',None),hits[-1]
            print('PASS forwarded headers overwritten; operator credential not forwarded')
            print(f'{len(cases)+1} real nginx boundary cases passed')
        finally:
            proc.terminate(); proc.wait(timeout=5)
            origin.shutdown(); origin.server_close()

if __name__ == '__main__': main()
