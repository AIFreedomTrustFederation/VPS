#!/usr/bin/env bash
# AIFT S0.5 — isolated Mox protocol acceptance; no production changes.
set -Eeuo pipefail
set +x
umask 077
export AIFT_QA_SCRIPT_PATH="${BASH_SOURCE[0]}"
export AIFT_QA_REPO="${AIFT_QA_REPO:-$HOME/VPS}"
export AIFT_QA_REF="${AIFT_QA_REF:-0277b527adea6cc03cdf1489b2f0251b281007ba}"
export AIFT_MOX_BIN="${AIFT_MOX_BIN:-$HOME/.aift-sacramento-node-001/mail/bin/mox}"
command -v python3 >/dev/null || { echo 'FAIL: python3 is required'; exit 2; }
exec python3 - <<'PY'
import datetime, hashlib, imaplib, json, os, re, secrets, shutil, signal, smtplib, socket, ssl, subprocess, sys, tempfile, time, uuid
from email.message import EmailMessage
from email import policy
from email.parser import BytesParser
from pathlib import Path

os.umask(0o077)
repo=Path(os.environ['AIFT_QA_REPO']).expanduser().resolve()
ref=os.environ['AIFT_QA_REF']
mox=Path(os.environ['AIFT_MOX_BIN']).expanduser().resolve()
branch='feat/federation-mail-s01-private-imap'
source='ops/mail/termux/mox/domains.loopback.conf.template'
addresses=[f'fiam-acceptance-{i:02d}@mail.aifreedomtrust.com' for i in range(1,7)]
control='mox@localhost'
started=datetime.datetime.now(datetime.timezone.utc)
evidence_dir=Path.home()/'.aift-mail-evidence'
evidence_dir.mkdir(mode=0o700, exist_ok=True)
receipt_path=evidence_dir/f's05-{started.strftime("%Y%m%dT%H%M%SZ")}-{uuid.uuid4().hex[:8]}.json'
receipt={'schema':'aift.mail.isolated-acceptance.v1','scope':'LOCAL_ISOLATED_PROTOCOL_ONLY','startedAt':started.isoformat(),'candidateRequested':ref,'candidateCommit':None,'checks':[],'result':'FAIL','hostedAccepted':False,'productionCommissioned':False,'publicSmtpTested':False,'cleanup':'NOT_STARTED'}
proc=None; work=None; cfg=None; logfile=None; stage='preflight'; confidential=[]

def check(condition, label):
    global stage
    stage=label
    if not condition:
        receipt['checks'].append({'name':label,'status':'FAIL'})
        raise RuntimeError(label)
    receipt['checks'].append({'name':label,'status':'PASS'})
    print('PASS:',label,flush=True)

def run(args, *, input=None, timeout=45, cwd=None):
    global stage
    result=subprocess.run([str(x) for x in args],input=input,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,cwd=cwd)
    if result.returncode:
        # Only fixture-generated data is in these logs. Redact secrets nonetheless.
        output=(result.stdout+result.stderr).decode(errors='replace')[-2400:]
        for s in confidential: output=output.replace(s,'<redacted>')
        print('Command diagnostic:', output, file=sys.stderr,flush=True)
        raise RuntimeError(f'{stage}: command exited {result.returncode}')
    return result.stdout

def git(*args): return run(['git','-C',repo,*args])
def ctl(*args,input=None): return run([mox,'-config',cfg/'mox.conf',*args],input=input,cwd=work)
def digest(data): return hashlib.sha256(data).hexdigest()
def selected(box, readonly=False):
    status,_=box.select('INBOX',readonly=readonly)
    if status!='OK': raise RuntimeError('SELECT failed')
    _,vals=box.response('UIDVALIDITY')
    if not vals or not vals[0] or not vals[0].isdigit() or int(vals[0])<=0: raise RuntimeError('Invalid UIDVALIDITY')
    return int(vals[0])
def uids(box):
    status, data=box.uid('SEARCH',None,'ALL')
    if status!='OK' or not data: raise RuntimeError('UID SEARCH ALL failed')
    return set((data[0] or b'').split())
def find(box, mid, wait=0):
    end=time.monotonic()+wait
    while True:
        status,data=box.uid('SEARCH',None,'HEADER','Message-ID',f'"{mid}"')
        if status!='OK' or not data: raise RuntimeError('UID SEARCH failed')
        matches=(data[0] or b'').split()
        if len(matches)>1: raise RuntimeError('Duplicate fixture delivery')
        if matches: return matches[0]
        if time.monotonic()>=end: return None
        time.sleep(.5)
def deliver(addr,port):
    mid=f'<{uuid.uuid4().hex}@localhost>'
    marker=secrets.token_hex(16)
    msg=EmailMessage();msg['From']=control;msg['To']=addr;msg['Subject']='AIFT isolated acceptance';msg['Message-ID']=mid;msg.set_content(marker)
    with smtplib.SMTP('127.0.0.1',port,timeout=12) as smtp:
        if smtp.send_message(msg): raise RuntimeError('SMTP recipient refused')
    return mid,marker

def open_box(addr,password,context,port):
    box=imaplib.IMAP4_SSL('localhost',port,ssl_context=context,timeout=12)
    try:
        status,_=box.login(addr,password)
        if status!='OK': raise RuntimeError('LOGIN failed')
        return box
    except BaseException:
        try: box.shutdown()
        except Exception: pass
        raise

def remove(box,uid):
    status,_=box.uid('STORE',uid,'+FLAGS.SILENT',r'(\Deleted)')
    if status!='OK': raise RuntimeError('UID STORE failed')
    status,_=box.uid('EXPUNGE',uid)
    if status!='OK': raise RuntimeError('UID EXPUNGE failed')

def cleanup():
    global proc,logfile
    if proc is not None:
        # Stop only the process group created by this program. No pkill or live service scripts.
        try:
            if proc.poll() is None:
                try: ctl('stop')
                except Exception: pass
                try: proc.wait(timeout=8)
                except subprocess.TimeoutExpired: pass
            try: os.killpg(proc.pid,signal.SIGTERM)
            except ProcessLookupError: pass
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid,signal.SIGKILL);proc.wait(timeout=5)
            # A proot child may outlive its parent: check entire private process group.
            try: os.killpg(proc.pid,0)
            except ProcessLookupError: pass
            else:
                try: os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                end=time.monotonic()+4
                while True:
                    try: os.killpg(proc.pid,0)
                    except ProcessLookupError: break
                    if time.monotonic()>=end: raise RuntimeError('Isolated process group still present')
                    time.sleep(.2)
        finally:
            if logfile is not None: logfile.close()
    if work is not None: shutil.rmtree(work)
    receipt['cleanup']='PASS'

def interrupted(sig, frame): raise KeyboardInterrupt(f'signal {sig}')
signal.signal(signal.SIGTERM,interrupted)
signal.signal(signal.SIGHUP,interrupted)

try:
    check(bool(re.fullmatch(r'[0-9a-f]{40}',ref)), 'Exact candidate SHA provided')
    check(repo.is_dir() and shutil.which('git') is not None,'Local Git repository available')
    check(mox.is_file() and os.access(mox,os.X_OK),'Installed Mox executable available')
    stage='Read pinned Git candidate'
    exists=subprocess.run(['git','-C',str(repo),'cat-file','-e',ref+'^{commit}'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    if not exists:
        # Fetch objects only; no checkout, merge, pull or reset.
        git('fetch','--no-tags','origin',f'refs/heads/{branch}')
    commit=git('rev-parse',ref+'^{commit}').decode().strip()
    check(commit==ref,'Pinned candidate commit verified')
    receipt['candidateCommit']=commit
    receipt['localCheckout']=git('rev-parse','HEAD').decode().strip()
    template=git('show',f'{commit}:{source}')
    receipt['candidateDomainTemplateSha256']=digest(template)
    receipt['candidateDomainTemplatePath']=source
    path=Path(os.environ['AIFT_QA_SCRIPT_PATH'])
    if path.is_file(): receipt['harnessSha256']=digest(path.read_bytes())
    receipt['moxVersion']=run([mox,'version']).decode().strip()
    receipt['moxBinarySha256']=digest(mox.read_bytes())
    check(all(a.encode() in template for a in addresses),'Candidate contains all six Federation addresses')
    work=Path(tempfile.mkdtemp(prefix='.aift-s05-',dir=Path.home()));cfg=work/'instance'
    stage='Native Mox configuration generation'
    run([mox,'localserve','-initonly','-ip','127.0.0.1','-dir',cfg],cwd=work,timeout=60)
    stage='Validate original Mox configuration'
    ctl('config','test')
    check(True,'Native static and dynamic configuration valid')
    static=cfg/'mox.conf';text=static.read_text();ports={};held=[]
    try:
        # Reserve every native listener until the whole configuration is written.
        for old in set(map(int,re.findall(r'(?m)^\t+Port:[ \t]*(\d+)[ \t]*$',text))):
            if old==0: continue
            s=socket.socket();s.bind(('127.0.0.1',0));held.append(s);ports[old]=s.getsockname()[1]
        check({1025,1993,1081}.issubset(ports),'Native SMTP, IMAPS and metrics ports found')
        for name in ('relay','sink'):
            s=socket.socket();s.bind(('127.0.0.1',0));held.append(s);ports[name]=s.getsockname()[1]
        text=re.sub(r'(?m)^(\t+Port:[ \t]*)(\d+)[ \t]*$',lambda m:m.group(1)+str(ports.get(int(m.group(2)),int(m.group(2)))),text)
        static.write_text(text)
        # Use exact candidate dynamic configuration; webhook targets are unused isolated ports,
        # never the running Federation relay or sink. All credentials are throwaway.
        rendered=template.decode()
        for key,value in {'RELAY_PORT':str(ports['relay']),'SINK_PORT':str(ports['sink']),'WEBHOOK_TOKEN':secrets.token_hex(32),'INCOMING_TOKEN':secrets.token_hex(32)}.items():
            if key.endswith('TOKEN'): confidential.append(value)
            rendered=rendered.replace('{{'+key+'}}',value)
        # Documentation comments may mention placeholders, but all actual values must resolve.
        check(not re.search(r'\{\{[^}]+\}\}',rendered),'Candidate dynamic placeholders resolved')
        (cfg/'domains.conf').write_text(rendered)
        stage='Validate native static plus candidate dynamic configuration'
        ctl('config','test')
        check(True,'Isolated native static and exact candidate dynamic config valid')
    finally:
        for s in held:s.close()
    receipt['isolatedPorts']={str(k):v for k,v in ports.items()}
    ctx=ssl.create_default_context(cafile=str(cfg/'localhost.crt'));ctx.minimum_version=ssl.TLSVersion.TLSv1_2
    check(ctx.check_hostname and ctx.verify_mode==ssl.CERT_REQUIRED,'TLS certificate and hostname verification enabled')
    wrapper=[];prefix=os.environ.get('PREFIX','')
    if not Path('/etc/resolv.conf').is_file() and prefix and (Path(prefix)/'etc/resolv.conf').is_file() and shutil.which('proot'):
        wrapper=['proot','-b',str(Path(prefix)/'etc/resolv.conf')+':/etc/resolv.conf']
    logfile=(work/'mox.log').open('wb')
    stage='Start isolated Mox'
    proc=subprocess.Popen([*wrapper,str(mox),'-loglevel','info','localserve','-dir',str(cfg)],cwd=work,stdout=logfile,stderr=subprocess.STDOUT,start_new_session=True)
    end=time.monotonic()+35
    while True:
        if proc.poll() is not None: raise RuntimeError(f'Isolated Mox exited {proc.returncode}')
        try:
            with socket.create_connection(('127.0.0.1',ports[1993]),timeout=1): pass
            break
        except OSError:
            if time.monotonic()>=end: raise RuntimeError('IMAPS listener startup timeout')
            time.sleep(.3)
    check(True,'Actual isolated Mox IMAPS listener started')
    stage='Set isolated account passwords'
    pw=secrets.token_hex(32);cpw=secrets.token_hex(32);spw=secrets.token_hex(32);apw=secrets.token_hex(32)
    confidential.extend([pw,cpw,spw,apw])
    for account,password in [('fiam-acceptance',pw),('mox',cpw),('no-reply',spw)]:
        ctl('setaccountpassword',account,input=(password+'\n').encode())
    ctl('setadminpassword',input=(apw+'\n').encode())
    check(True,'Dedicated and control account passwords set privately')
    listing=ctl('config','account','addresses','fiam-acceptance').decode().splitlines()
    check(set(listing)==set(addresses),'Mox confirms exact six-address FIAM account ownership')
    for addr in addresses:
        check(ctl('config','address','account',addr).decode().strip()=='fiam-acceptance',f'Address ownership {addr.split("@")[0]}')
    stage='Authenticated IMAPS'
    with open_box(addresses[0],pw,ctx,ports[1993]) as box,open_box(control,cpw,ctx,ports[1993]) as other:
        check(box.sock.version() in ('TLSv1.2','TLSv1.3'),'Real IMAPS TLS handshake and FIAM login')
        status,caps=box.capability()
        check(status=='OK' and b'UIDPLUS' in b' '.join(caps).upper().split(),'UIDPLUS advertised by actual server')
        validity=selected(box);other_validity=selected(other)
        receipt['uidValidity']=validity
        check(validity>0 and other_validity>0,'SELECT succeeds and UIDVALIDITY is positive for both accounts')
        check(not uids(box) and not uids(other),'Both isolated inboxes initially empty')
        fixtures=[]
        for i,addr in enumerate(addresses,1):
            stage=f'SMTP delivery {i}/6'
            mid,marker=deliver(addr,ports[1025]);uid=find(box,mid,20)
            check(uid is not None,f'Actual SMTP delivery {i}/6 to FIAM inbox')
            status,data=box.uid('FETCH',uid,'(BODY.PEEK[])')
            raw=next((x[1] for x in data if isinstance(x,tuple)),b'') if status=='OK' else b''
            msg=BytesParser(policy=policy.default).parsebytes(raw)
            check(bool(raw) and str(msg['To'])==addr and str(msg['Message-ID'])==mid and marker in msg.get_content(),f'Actual message retrieval and content {i}/6')
            fixtures.append((mid,uid))
        check(len({u for _,u in fixtures})==6,'All six messages have distinct UIDs')
        mid_control,_=deliver(control,ports[1025]);uid_control=find(other,mid_control,20)
        check(uid_control is not None,'Separate control account received its own message')
        check(all(find(other,mid) is None for mid,_ in fixtures) and find(box,mid_control) is None,'Cross-account mailbox isolation verified')
        target=fixtures[0][1];preserve=fixtures[1][1]
        status,_=box.uid('STORE',preserve,'+FLAGS.SILENT',r'(\Deleted)')
        check(status=='OK','Unrelated message independently flagged Deleted')
        remove(box,target)
        check(find(box,fixtures[0][0]) is None,'UID-specific expunge removed only target')
        check(all(find(box,mid)==uid for mid,uid in fixtures[1:]) and find(other,mid_control)==uid_control,'Other five messages and control message preserved, including flagged message')
        status,_=box.uid('STORE',preserve,'-FLAGS.SILENT',r'(\Deleted)')
        check(status=='OK','Preserved message flag restored')
        check(selected(box)==validity,'UIDVALIDITY remains stable after expunge and reselect')
        for _,uid in fixtures[1:]: remove(box,uid)
        remove(other,uid_control)
        check(not uids(box) and not uids(other),'All test messages removed with targeted cleanup')
    # Negative TLS test: the isolated certificate must not be trusted by the ordinary system trust store.
    stage='Untrusted certificate rejection'
    try:
        unexpected=imaplib.IMAP4_SSL('localhost',ports[1993],ssl_context=ssl.create_default_context(),timeout=12)
    except ssl.SSLCertVerificationError: check(True,'Untrusted certificate rejected')
    else:
        unexpected.shutdown();check(False,'Untrusted certificate rejected')
    stage='Wrong password rejection'
    try:
        unexpected=open_box(addresses[0],secrets.token_hex(32),ctx,ports[1993])
    except imaplib.IMAP4.error: check(True,'Incorrect credentials rejected')
    else:
        unexpected.logout();check(False,'Incorrect credentials rejected')
    receipt['result']='PASS'
except BaseException as exc:
    receipt['failureStage']=stage;receipt['errorType']=type(exc).__name__
    detail=str(exc)
    for s in confidential: detail=detail.replace(s,'<redacted>')
    receipt['error']=detail[:400]
    print(f'FAIL [{stage}]: {type(exc).__name__}: {detail[:400]}',file=sys.stderr,flush=True)
    if work is not None and (work/'mox.log').is_file():
        try:
            tail=(work/'mox.log').read_text(errors='replace')[-2500:]
            for s in confidential: tail=tail.replace(s,'<redacted>')
            print('Isolated Mox diagnostic (fixture data only):\n'+tail,file=sys.stderr,flush=True)
        except OSError:pass
finally:
    try: cleanup()
    except BaseException as exc:
        receipt['result']='FAIL';receipt['cleanup']='FAILED';receipt['cleanupError']=type(exc).__name__
        print('FAIL: isolated cleanup; inspect temporary test directory:',work,file=sys.stderr)
    receipt['finishedAt']=datetime.datetime.now(datetime.timezone.utc).isoformat()
    receipt['passedChecks']=sum(c['status']=='PASS' for c in receipt['checks'])
    receipt_path.write_text(json.dumps(receipt,indent=2)+'\n')
    print('\n=== AIFT S0.5 RECEIPT ===',flush=True)
    print(receipt_path,flush=True)
    print(json.dumps(receipt,indent=2),flush=True)
    print('RESULT:',receipt['result'],flush=True)
sys.exit(0 if receipt['result']=='PASS' and receipt['cleanup']=='PASS' else 1)
PY
