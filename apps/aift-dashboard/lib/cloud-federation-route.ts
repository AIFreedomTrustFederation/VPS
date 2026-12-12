import { cloudStatus } from './cloud-status';
import { runFederationRp } from './fuip-rp.mjs';
const ORIGIN='https://vps.aifreedomtrust.com';
const PATH='/cloud/federation';
export async function handleCloudFederation(request: Request): Promise<Response> {
  const env=process.env;
  if(env.AIFT_CLOUD_FEDERATION_ENABLED!=='true'||cloudStatus(env).status!==200||
      request.headers.get('host')!=='vps.aifreedomtrust.com'||request.headers.get('x-forwarded-proto')!=='https') {
    return new Response('Federation preview unavailable',{status:503,headers:{'cache-control':'no-store','content-type':'text/plain'}});
  }
  const url=new URL(request.url);
  if(![PATH,PATH+'/callback'].includes(url.pathname))return new Response('Not found',{status:404});
  const canonical=new Request(ORIGIN+url.pathname+url.search,request);
  return runFederationRp(canonical,{enabled:true,origin:ORIGIN,path:PATH,redirectUri:ORIGIN+PATH+'/callback',title:'AIFT Sovereign Cloud — Federation preview',clientId:env.AIFT_CLOUD_FEDERATION_CLIENT_ID||'',clientSecret:env.AIFT_CLOUD_FEDERATION_CLIENT_SECRET||'',resourceServerId:env.AIFT_CLOUD_FEDERATION_RESOURCE_ID||'',resourceSecret:env.AIFT_CLOUD_FEDERATION_RESOURCE_SECRET||'',sessionKey:env.AIFT_CLOUD_FEDERATION_SESSION_KEY||'',audience:'aift-cloud',tenant:'self',resource:'preview',scope:'cloud:workspace:read'},
    req=>fetch(req),
    async ()=>['Sovereign Cloud: configured private read-only preview','No compute, storage, deployment, operator or workload authority granted.']);
}
