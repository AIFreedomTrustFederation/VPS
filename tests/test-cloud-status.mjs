import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, chmodSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { issueCloudSession, validCloudSession, revokeCloudSession, CLOUD_SESSION_MAX_AGE_SECONDS } from '../apps/aift-dashboard/lib/cloud-session-store.ts';
import { cloudStatus, cloudPreviewRouteAllowed } from '../apps/aift-dashboard/lib/cloud-status.ts';
const good = { AIFT_CLOUD_OPERATOR_PREVIEW:'true', AIFT_DASHBOARD_TOKEN:'synthetic-fixture', AIFT_CLOUD_SESSION_DB:'/private/sessions.sqlite' };
test('default disabled; exact opt-in only', () => {
  for (const flag of [undefined,'','True',' true','1','true\n']) {
    assert.equal(cloudStatus({...good,AIFT_CLOUD_OPERATOR_PREVIEW:flag}).status,503);
  }
  assert.equal(cloudStatus(good).status,200);
});
test('missing auth configuration and nonempty local execution switch fail closed', () => {
  for (const token of [undefined,'','   ']) assert.equal(cloudStatus({...good,AIFT_DASHBOARD_TOKEN:token}).status,503);
  for (const value of ['1','true','0','false']) assert.equal(cloudStatus({...good,AIFT_ENABLE_LOCAL_EXEC_ROUTES:value}).status,503);
});
test('marker exposes only fixed fields and no readiness claim', () => {
  assert.deepEqual(cloudStatus({...good,VPS_SSH_KEY:'never-output'}),{status:200,body:{service:'aift-cloud',protocol:1,mode:'operator-preview',state:'configured'}});
  assert.deepEqual(cloudStatus({}),{status:503,body:{service:'aift-cloud',protocol:1,mode:'operator-preview',state:'unavailable'}});
});

test('operator preview origin only serves explicit safe routes and session methods', () => {
  for (const path of ['/cloud','/login','/api/health','/api/cloud-status','/_next/static/app.js','/icons/a.png','/manifest.webmanifest']) {
    assert.equal(cloudPreviewRouteAllowed('GET',path),true,path);
    assert.equal(cloudPreviewRouteAllowed('HEAD',path),true,path);
    assert.equal(cloudPreviewRouteAllowed('POST',path),false,path);
  }
  for(const verb of ['GET','HEAD','POST'])assert.equal(cloudPreviewRouteAllowed(verb,'/cloud/federation'),true);
  for(const verb of ['GET','HEAD'])assert.equal(cloudPreviewRouteAllowed(verb,'/cloud/federation/callback'),true);
  for(const verb of ['POST','DELETE','PUT'])assert.equal(cloudPreviewRouteAllowed(verb,'/cloud/federation/callback'),false);
  assert.equal(cloudPreviewRouteAllowed('DELETE','/cloud/federation'),false);
  assert.equal(cloudPreviewRouteAllowed('GET','/cloud/federation/other'),false);
  assert.equal(cloudPreviewRouteAllowed('POST','/api/session'),true);
  assert.equal(cloudPreviewRouteAllowed('DELETE','/api/session'),true);
  assert.equal(cloudPreviewRouteAllowed('GET','/api/session'),false);
  for (const path of ['/','/shell','/apps','/api/nodes','/api/nodes/heartbeat','/api/workspaces/run-build','/api/webai/conversations','/api/local-action-logs','/sw.js','/api/cloud-status/extra','/_next/static/../api/health','/_next/static/%2e%2e/x','/icons//a.png']) {
    for (const method of ['GET','HEAD','POST','DELETE']) {
      assert.equal(cloudPreviewRouteAllowed(method,path),false,method+' '+path);
    }
  }
});

test('durable cloud session rotation, expiry, individual revocation and fail-closed storage', () => {
  const root = mkdtempSync(join(tmpdir(), 'aift-preview-'));
  const db = join(root,'private','sessions.sqlite');
  const key = 'test-only-preview-credential';
  const now = 1800000000;
  try {
    const first = issueCloudSession(db,key,'',now);
    const second = issueCloudSession(db,key,'',now);
    assert.notEqual(first,second);
    assert.equal(validCloudSession(db,key,first,now),true);
    assert.equal(validCloudSession(db,key,second,now),true);
    assert.equal(validCloudSession(db,'rotated',first,now),false);
    assert.equal(validCloudSession(db,key,first,now+CLOUD_SESSION_MAX_AGE_SECONDS),false);
    assert.equal(validCloudSession(db,key,'f'.repeat(64),now),false);
    const third = issueCloudSession(db,key,first,now);
    assert.equal(validCloudSession(db,key,first,now),false);
    assert.equal(validCloudSession(db,key,third,now),true);
    revokeCloudSession(db,key,second);
    assert.equal(validCloudSession(db,key,second,now),false);
    assert.equal(validCloudSession(db,key,third,now),true);
    revokeCloudSession(db,key,second); // idempotent
    const raw = readFileSync(db);
    for (const secret of [first,second,third,key]) assert.equal(raw.includes(secret),false);
    chmodSync(db,0o644);
    assert.equal(validCloudSession(db,key,third,now),false);
    assert.throws(() => issueCloudSession(db,key,'',now));
    assert.throws(() => revokeCloudSession(db,key,third));
    chmodSync(db,0o600);
    assert.equal(validCloudSession(db,key,third,now),true);
    const unsafe = join(root,'unsafe');
    mkdirSync(unsafe,{mode:0o755});
    assert.throws(() => issueCloudSession(join(unsafe,'sessions.sqlite'),key,'',now));
    assert.equal(cloudStatus({...good,AIFT_CLOUD_SESSION_DB:undefined}).status,503);
  } finally { rmSync(root,{recursive:true,force:true}); }
});
