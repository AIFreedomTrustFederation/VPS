import test from 'node:test';
import assert from 'node:assert/strict';
import { cloudStatus, cloudPreviewRouteAllowed } from '../apps/aift-dashboard/lib/cloud-status.ts';
const good = { AIFT_CLOUD_OPERATOR_PREVIEW:'true', AIFT_DASHBOARD_TOKEN:'synthetic-fixture' };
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
  assert.equal(cloudPreviewRouteAllowed('POST','/api/session'),true);
  assert.equal(cloudPreviewRouteAllowed('DELETE','/api/session'),true);
  assert.equal(cloudPreviewRouteAllowed('GET','/api/session'),false);
  for (const path of ['/','/shell','/apps','/api/nodes','/api/nodes/heartbeat','/api/workspaces/run-build','/api/webai/conversations','/api/local-action-logs','/sw.js','/api/cloud-status/extra','/_next/static/../api/health','/_next/static/%2e%2e/x','/icons//a.png']) {
    for (const method of ['GET','HEAD','POST','DELETE']) {
      assert.equal(cloudPreviewRouteAllowed(method,path),false,method+' '+path);
    }
  }
});
