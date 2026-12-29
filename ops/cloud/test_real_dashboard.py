#!/usr/bin/env python3
"""Actual built Next.js + nginx over TLS. Ephemeral credentials; no production access."""
import base64, hashlib, http.client, json, os, pathlib, shutil, socket, ssl, subprocess, tempfile, time
ROOT = pathlib.Path(__file__).resolve().parents[2]
APP = ROOT / 'apps/aift-dashboard'
TOKEN = 'synthetic-cloud-dashboard-token-only'
ORIGIN = 'https://vps.aifreedomtrust.com'
def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
def stop(p):
    if p is not None and p.poll() is None:
        p.terminate()
        try: p.wait(timeout=10)
        except subprocess.TimeoutExpired: p.kill(); p.wait()
def main():
    assert (APP/'.next/BUILD_ID').is_file(), 'build the dashboard first'
    nginx = shutil.which('nginx')
    assert nginx and shutil.which('openssl')
    with tempfile.TemporaryDirectory() as raw:
        tmp=pathlib.Path(raw); upstream=port(); gateway=port()
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost','-addext','subjectAltName=DNS:localhost','-keyout',str(tmp/'key.pem'),'-out',str(tmp/'cert.pem')],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        (tmp/'auth').write_text('operator:{SHA}'+base64.b64encode(hashlib.sha1(b'fixture-password').digest()).decode()+'\n')
        snippet=(ROOT/'ops/cloud/operator-preview.conf').read_text().replace('/etc/nginx/aift-cloud.htpasswd',str(tmp/'auth')).replace('127.0.0.1:3000',f'127.0.0.1:{upstream}')
        (tmp/'preview.conf').write_text(snippet)
        cfg=tmp/'nginx.conf'
        cfg.write_text(f'worker_processes 1; pid {tmp}/nginx.pid; error_log {tmp}/error.log; events {{ worker_connections 64; }} http {{ access_log off; client_body_temp_path {tmp}/body; proxy_temp_path {tmp}/proxy; server {{ listen 127.0.0.1:{gateway} ssl; server_name localhost; ssl_certificate {tmp}/cert.pem; ssl_certificate_key {tmp}/key.pem; include {tmp}/preview.conf; }} }}')
        subprocess.run([nginx,'-t','-c',str(cfg),'-p',str(tmp)],check=True)
        env=dict(os.environ, NODE_ENV='production', AIFT_CLOUD_OPERATOR_PREVIEW='true', AIFT_DASHBOARD_TOKEN=TOKEN, AIFT_CLOUD_SESSION_DB=str(tmp/'sessions'/'sessions.sqlite'), AIFT_ENABLE_LOCAL_EXEC_ROUTES='', NEXT_TELEMETRY_DISABLED='1')
        server=None; proxy=None
        with (tmp/'next.log').open('w') as log:
            try:
                server=subprocess.Popen(['node','node_modules/next/dist/bin/next','start','--hostname','127.0.0.1','--port',str(upstream)],cwd=APP,env=env,stdout=log,stderr=subprocess.STDOUT)
                proxy=subprocess.Popen([nginx,'-c',str(cfg),'-p',str(tmp),'-g','daemon off;'])
                ctx=ssl.create_default_context(cafile=str(tmp/'cert.pem'))
                auth='Basic '+base64.b64encode(b'operator:fixture-password').decode()
                def request(method,path,authenticated=False,body=None,headers=None):
                    c=http.client.HTTPSConnection('localhost',gateway,timeout=5,context=ctx)
                    try:
                        h={'Authorization':auth} if authenticated else {}
                        h.update(headers or {})
                        c.request(method,path,body=body,headers=h)
                        response=c.getresponse()
                        data=response.read(2*1024*1024)
                        assert response.getheader('Cache-Control')=='no-store', (method,path,response.status)
                        return response.status,dict((k.lower(),v) for k,v in response.getheaders()),data
                    finally:c.close()
                for _ in range(60):
                    if server.poll() is not None: raise AssertionError('Next.js exited before readiness')
                    try:
                        code,_,body=request('GET','/api/cloud-status')
                        if code==200: break
                    except (OSError,http.client.HTTPException): pass
                    time.sleep(.5)
                else: raise AssertionError('actual cloud marker did not become ready')
                assert json.loads(body)=={'service':'aift-cloud','protocol':1,'mode':'operator-preview','state':'configured'}
                print('PASS actual HTTPS configuration marker')
                assert request('GET','/cloud')[0]==401
                assert request('GET','/login')[0]==401
                code,h,_=request('GET','/cloud',True)
                assert code in (307,308) and h['location'].endswith('/login?next=/cloud'),(code,h.get('location'))
                assert request('GET','/login?next=/cloud',True)[0]==200
                # Federation relying party is off without explicit configuration; the edge gate remains.
                assert request('GET','/cloud/federation')[0]==401
                assert request('GET','/cloud/federation',True)[0]==503
                assert request('GET','/cloud/federation/callback',True)[0]==503
                assert request('GET','/cloud/federation/extra',True)[0]==404
                print('PASS two independent authentication boundaries')
                payload=json.dumps({'token':TOKEN})
                base={'Content-Type':'application/json','Origin':ORIGIN}
                assert request('POST','/api/session',False,payload,base)[0]==401
                assert request('POST','/api/session',True,payload,{**base,'Origin':'https://evil.invalid'})[0]==403
                assert request('POST','/api/session',True,payload,{'Content-Type':'application/json'})[0]==403
                assert request('POST','/api/session',True,payload,{**base,'Content-Type':'text/plain'})[0]==415
                assert request('POST','/api/session',True,json.dumps({'token':'wrong'}),base)[0]==401
                code,h,_=request('POST','/api/session',True,payload,base)
                assert code==200
                cookie=h['set-cookie']; lower=cookie.lower()
                assert all(x in lower for x in ['httponly','secure','samesite=strict'])
                assert TOKEN not in cookie and cookie.startswith('__Host-aift_cloud_session=')
                session=cookie.split(';',1)[0]
                code,_,body=request('GET','/cloud',True,headers={'Cookie':session})
                assert code==200 and b'Authenticated remote operator preview' in body and TOKEN.encode() not in body
                assert request('GET','/cloud',True,headers={'Cookie':'__Host-aift_cloud_session=forged'})[0] in (307,308)
                print('PASS real sign-in, secure cookie, authenticated rendering and forged session rejection')
                for method,path in [('GET','/api/health'),('GET','/api/local-action-logs'),('GET','/api/webai/conversations'),('POST','/api/workspaces/run-build'),('POST','/api/nodes/heartbeat'),('GET','/shell'),('GET','/sw.js')]:
                    assert request(method,path,True,headers={'Cookie':session})[0]==404,(method,path)
                print('PASS private administration and workload paths denied even with session')
                # Exercise the actual application origin, not the nginx allowlist.
                # A valid dashboard token/session must not restore local-mode APIs.
                for method,path in [('GET','/'),('GET','/apps'),('GET','/shell'),
                                    ('GET','/api/local-action-logs'),('GET','/api/webai/conversations'),
                                    ('POST','/api/workspaces/run-build'),('POST','/api/nodes/heartbeat')]:
                    conn=http.client.HTTPConnection('127.0.0.1',upstream,timeout=5)
                    try:
                        conn.request(method,path,headers={'Authorization':'Bearer '+TOKEN,'Cookie':session})
                        res=conn.getresponse()
                        assert res.status==404,(method,path,res.status)
                        assert res.getheader('Cache-Control')=='no-store'
                        res.read(65536)
                    finally: conn.close()
                conn=http.client.HTTPConnection('127.0.0.1',upstream,timeout=5)
                try:
                    conn.request('GET','/api/cloud-status')
                    res=conn.getresponse()
                    assert res.status==200
                    res.read(65536)
                finally: conn.close()
                print('PASS actual origin denies seven local-mode routes despite valid credentials')
                # Restart the real application process; the private SQLite store is retained.
                stop(server)
                server=subprocess.Popen(['node','node_modules/next/dist/bin/next','start','--hostname','127.0.0.1','--port',str(upstream)],cwd=APP,env=env,stdout=log,stderr=subprocess.STDOUT)
                for _ in range(60):
                    if server.poll() is not None: raise AssertionError('Next.js exited during restart')
                    try:
                        if request('GET','/api/cloud-status')[0]==200: break
                    except (OSError,http.client.HTTPException): pass
                    time.sleep(.5)
                else: raise AssertionError('restart readiness failed')
                assert request('GET','/cloud',True,headers={'Cookie':session})[0]==200
                code,h,_=request('POST','/api/session',True,payload,base)
                assert code==200
                other=h['set-cookie'].split(';',1)[0]
                assert other!=session
                assert request('DELETE','/api/session',True,headers={'Cookie':session,'Origin':'https://evil.invalid'})[0]==403
                code,h,_=request('DELETE','/api/session',True,headers={'Cookie':session,'Origin':ORIGIN})
                assert code==200 and 'max-age=0' in h['set-cookie'].lower()
                assert request('GET','/cloud',True)[0] in (307,308)
                assert request('GET','/cloud',True,headers={'Cookie':session})[0] in (307,308)
                assert request('GET','/cloud',True,headers={'Cookie':other})[0]==200
                print('PASS durable session restart, logout replay denial and independent session isolation')
                print('Actual Next.js + nginx HTTPS operator acceptance passed')
            finally:
                stop(proxy); stop(server)
if __name__=='__main__': main()
