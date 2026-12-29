// Server-only, restricted Federation relying-party transport. No generic SDK or
// workload authority. The two first clients use the same reviewed source blob.
const ISSUER='https://identity.aifreedomtrust.com';
const TOKEN=/^[A-Za-z0-9_-]{43}$/;
const b64=x=>btoa(String.fromCharCode(...new Uint8Array(x))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
function un64(x){if(typeof x!=='string'||!/^[A-Za-z0-9_-]+$/.test(x))throw Error('encoding');return Uint8Array.from(atob(x.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-x.length%4)%4)),c=>c.charCodeAt(0));}
const enc=new TextEncoder(),dec=new TextDecoder('utf-8',{fatal:true});
const rand=()=>b64(crypto.getRandomValues(new Uint8Array(32)));
const now=()=>Math.floor(Date.now()/1000);
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const headers={'cache-control':'no-store','pragma':'no-cache','referrer-policy':'no-referrer','x-content-type-options':'nosniff','x-frame-options':'DENY','strict-transport-security':'max-age=31536000','content-security-policy':"default-src 'none'; base-uri 'none'; frame-ancestors 'none'; style-src 'unsafe-inline'; form-action 'self' "+ISSUER};
function page(title,content,status=200){return new Response('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+esc(title)+'</title><style>body{font:16px system-ui;background:#111922;color:#e5edf6;margin:0}main{max-width:42rem;margin:auto;padding:2rem 1rem}section,form{padding:1rem;border:1px solid #435369;border-radius:12px;margin:1rem 0}button{font:inherit;padding:.8rem;border:0;border-radius:8px;background:#a7f3d0;color:#132a20}a{color:#a7f3d0}li{overflow-wrap:anywhere}</style><main><p>AI Freedom Trust Federation</p><h1>'+esc(title)+'</h1>'+content+'</main></html>',{status,headers:{...headers,'content-type':'text/html; charset=utf-8'}});}
const failure=()=>page('Federation connection unavailable','<p>The connection could not be verified. No application authority was granted.</p>',503);
function cookie(name,value,age){return name+'='+value+'; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age='+age;}
function redirect(location,cookies=[]){const h=new Headers({...headers,location});for(const c of cookies)h.append('set-cookie',c);return new Response(null,{status:303,headers:h});}
function readCookie(request,name){const v=(request.headers.get('cookie')||'').split(';').map(x=>x.trim()).filter(x=>x.startsWith(name+'='));return v.length===1?v[0].slice(name.length+1):'';}
function configOK(c){
 try{return c&&c.enabled===true&&['https://booksmith.aifreedomtrust.com','https://vps.aifreedomtrust.com'].includes(c.origin)&&['/federation/booksmith','/cloud/federation'].includes(c.path)&&c.redirectUri===c.origin+c.path+'/callback'&&/^[A-Za-z0-9_-]{1,128}$/.test(c.clientId||'')&&/^[A-Za-z0-9_-]{1,128}$/.test(c.resourceServerId||'')&&[c.clientSecret,c.resourceSecret,c.sessionKey].every(x=>TOKEN.test(x||''))&&new Set([c.clientSecret,c.resourceSecret,c.sessionKey]).size===3&&((c.origin==='https://booksmith.aifreedomtrust.com'&&c.path==='/federation/booksmith'&&c.audience==='aift-booksmith'&&c.scope==='booksmith:read'&&c.tenant==='self'&&c.resource==='workspace')||(c.origin==='https://vps.aifreedomtrust.com'&&c.path==='/cloud/federation'&&c.audience==='aift-cloud'&&c.scope==='cloud:workspace:read'&&c.tenant==='self'&&c.resource==='preview'));}catch{return false;}
}
async function key(c){const raw=un64(c.sessionKey);if(raw.length!==32)throw Error('key');return crypto.subtle.importKey('raw',raw,'AES-GCM',false,['encrypt','decrypt']);}
const aad=(c,p)=>enc.encode('aift-fuip-rp/v1:'+c.origin+':'+c.clientId+':'+p);
async function seal(c,p,obj){const iv=crypto.getRandomValues(new Uint8Array(12)),cipher=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:aad(c,p)},await key(c),enc.encode(JSON.stringify(obj)));return b64(iv)+'.'+b64(cipher);}
async function open(c,p,value){
 try{if(typeof value!=='string'||value.length>2048)return null;const parts=value.split('.');if(parts.length!==2)return null;const iv=un64(parts[0]);if(iv.length!==12)return null;const bytes=await crypto.subtle.decrypt({name:'AES-GCM',iv,additionalData:aad(c,p)},await key(c),un64(parts[1]));const x=JSON.parse(dec.decode(bytes));return Number.isSafeInteger(x.exp)&&x.exp>now()&&x.exp<=now()+300?x:null;}catch{return null;}
}
function parseQuery(url,allowed){const o=Object.create(null);if(url.search.length>4096)throw Error('query');for(const [k,v] of url.searchParams){if(!allowed.includes(k)||Object.hasOwn(o,k)||v.length>2048)throw Error('query');o[k]=v;}return o;}
async function boundedText(r,limit){const reader=r.body?.getReader();if(!reader)throw Error('body');let n=0;const chunks=[];try{while(true){const {done,value}=await reader.read();if(done)break;n+=value.byteLength;if(n>limit){await reader.cancel();throw Error('size');}chunks.push(value);}}finally{reader.releaseLock();}const bytes=new Uint8Array(n);let off=0;for(const c of chunks){bytes.set(c,off);off+=c.byteLength;}return dec.decode(bytes);}
async function http(transport,path,options={}){
 const req=new Request(ISSUER+path,{...options,redirect:'error',signal:AbortSignal.timeout(10000)});
 const r=await transport(req);
 if(!r.ok||r.redirected)throw Error('issuer response');
 return r;
}
const basic=c=>'Basic '+btoa(c.clientId+':'+c.clientSecret);
async function jsonResponse(r){return JSON.parse(await boundedText(r,32768));}
async function verifyId(c,transport,jwt,nonce){
 if(typeof jwt!=='string'||jwt.length>8192)throw Error('token');
 const parts=jwt.split('.');if(parts.length!==3)throw Error('token');
 const h=JSON.parse(dec.decode(un64(parts[0]))),p=JSON.parse(dec.decode(un64(parts[1]))),t=now();
 if(h.alg!=='RS256'||typeof h.kid!=='string'||!/^[A-Za-z0-9_-]{1,80}$/.test(h.kid)||Object.hasOwn(h,'jku')||Object.hasOwn(h,'jwk')||Object.hasOwn(h,'crit')||p.iss!==ISSUER||p.aud!==c.clientId||p.nonce!==nonce||!TOKEN.test(p.sub||'')||!Number.isSafeInteger(p.exp)||!Number.isSafeInteger(p.iat)||!Number.isSafeInteger(p.auth_time)||p.exp<=t||p.iat>t+5||p.iat<t-300||p.exp-p.iat>300||p.auth_time>p.iat)throw Error('claims');
 const jwks=await jsonResponse(await http(transport,'/oauth/jwks'));
 if(!Array.isArray(jwks.keys)||jwks.keys.length>10)throw Error('keys');
 const found=jwks.keys.filter(k=>k.kid===h.kid&&k.kty==='RSA'&&k.alg==='RS256'&&k.use==='sig'&&k.e==='AQAB');
 if(found.length!==1||typeof found[0].n!=='string'||un64(found[0].n).length<256||un64(found[0].n).length>512)throw Error('key');
 const k=found[0],verify=await crypto.subtle.importKey('jwk',{kty:'RSA',n:k.n,e:k.e,alg:'RS256',use:'sig'}, {name:'RSASSA-PKCS1-v1_5',hash:'SHA-256'},false,['verify']);
 if(!await crypto.subtle.verify('RSASSA-PKCS1-v1_5',verify,un64(parts[2]),enc.encode(parts[0]+'.'+parts[1])))throw Error('signature');
 return p;
}
async function inspect(c,transport,access,subject){
 const g=await jsonResponse(await http(transport,'/identity/v1/introspect',{method:'POST',headers:{'content-type':'application/json',authorization:'Bearer '+c.resourceSecret},body:JSON.stringify({token:access,resourceServerId:c.resourceServerId})}));
 const t=now();
 if(g.active!==true||g.issuer!==ISSUER||g.client_id!==c.clientId||g.audience!==c.audience||g.subject!==subject||g.tenant!==c.tenant||g.resource!==c.resource||!Array.isArray(g.scopes)||g.scopes.length!==1||g.scopes[0]!==c.scope||!Number.isSafeInteger(g.expires_at)||g.expires_at<=t||g.expires_at>t+300)throw Error('grant');
 return g;
}
async function revoke(c,transport,access){await http(transport,'/oauth/revoke',{method:'POST',headers:{'content-type':'application/x-www-form-urlencoded',authorization:basic(c)},body:new URLSearchParams({token:access,token_type_hint:'access_token'})});}
export async function runFederationRp(request,c,transport,readResource){
 if(!configOK(c))return failure();
 const url=new URL(request.url);if(url.origin!==c.origin||![c.path,c.path+'/callback'].includes(url.pathname))return failure();
 const pendingName='__Host-aift_'+(c.audience==='aift-booksmith'?'booksmith':'cloud')+'_pending',sessionName=pendingName.replace('_pending','_federation');
 try{
  if(url.pathname===c.path+'/callback'){
   if(request.method!=='GET')return failure();
   const q=parseQuery(url,['code','state','iss','error','error_description']);
   const p=await open(c,'pending',readCookie(request,pendingName));
   if(!p||!TOKEN.test(p.verifier||'')||!TOKEN.test(p.nonce||'')||q.state!==p.state||q.iss!==ISSUER)throw Error('state');
   if(q.error||!TOKEN.test(q.code||''))return redirect(c.path,[cookie(pendingName,'',0)]);
   const result=await jsonResponse(await http(transport,'/oauth/token',{method:'POST',headers:{'content-type':'application/x-www-form-urlencoded',authorization:basic(c)},body:new URLSearchParams({grant_type:'authorization_code',code:q.code,redirect_uri:c.redirectUri,code_verifier:p.verifier})}));
   if(result.token_type!=='Bearer'||!TOKEN.test(result.access_token||'')||result.scope!=='openid '+c.scope)throw Error('token');
   const id=await verifyId(c,transport,result.id_token,p.nonce);
   const grant=await inspect(c,transport,result.access_token,id.sub);
   const exp=Math.min(id.exp,grant.expires_at);
   const session=await seal(c,'session',{access:result.access_token,subject:id.sub,exp});
   return redirect(c.path,[cookie(pendingName,'',0),cookie(sessionName,session,Math.max(1,exp-now()))]);
  }
  if(url.search)return failure();
  if(request.method==='POST'){
   if(request.headers.get('origin')!==c.origin||request.headers.get('content-type')?.split(';')[0].trim().toLowerCase()!=='application/x-www-form-urlencoded')return failure();
   const body=new URLSearchParams(await boundedText(request,256));if([...body].length!==1)throw Error('form');
   if(body.get('action')==='start'){
    const p={state:rand(),nonce:rand(),verifier:rand(),exp:now()+300};
    const challenge=b64(await crypto.subtle.digest('SHA-256',enc.encode(p.verifier)));
    const target=ISSUER+'/oauth/authorize?'+new URLSearchParams({response_type:'code',client_id:c.clientId,redirect_uri:c.redirectUri,scope:'openid '+c.scope,state:p.state,nonce:p.nonce,code_challenge:challenge,code_challenge_method:'S256',fuip_tenant:c.tenant,fuip_resource:c.resource});
    return redirect(target,[cookie(pendingName,await seal(c,'pending',p),300)]);
   }
   if(body.get('action')==='logout'){
    const s=await open(c,'session',readCookie(request,sessionName));if(s&&TOKEN.test(s.access))await revoke(c,transport,s.access);
    return redirect(c.path,[cookie(sessionName,'',0),cookie(pendingName,'',0)]);
   }
   return failure();
  }
  if(request.method!=='GET')return failure();
  const s=await open(c,'session',readCookie(request,sessionName));
  if(!s||!TOKEN.test(s.access||'')||!TOKEN.test(s.subject||''))return page(c.title,'<p>Sign in with your verified Federation account. This read-only application connection grants no operator or publishing authority.</p><form method="post"><button name="action" value="start">Continue with Federation</button></form>');
  const g=await inspect(c,transport,s.access,s.subject);
  const items=await readResource({access:s.access,subject:s.subject,grant:g});
  if(!Array.isArray(items)||items.length>500||items.some(x=>typeof x!=='string'))throw Error('resource');
  return page(c.title,'<p>Federation identity verified. Access is restricted to the approved application resource.</p><section><h2>Authorized resource</h2><ul>'+items.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul></section><form method="post"><button name="action" value="logout">Sign out of this application</button></form><a href="'+ISSUER+'/">Manage Federation identity</a>');
 }catch{return failure();}
}
