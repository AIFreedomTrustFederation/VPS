import test from 'node:test';
import assert from 'node:assert/strict';
import { cloudStatus } from '../apps/aift-dashboard/lib/cloud-status.ts';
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
