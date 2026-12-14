// Versioned Ed25519 storage receipts. Transport authentication remains separate.
import { sign, verify } from 'node:crypto';
export function validNodeId(id) { return typeof id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(id); }
function bytes({id,wireId,nodeId,recipient}) {
  return Buffer.from(JSON.stringify(['aift.native.storage-receipt.v1',id,wireId,nodeId,recipient,true,'native','hmac-v1']));
}
export function signStorageReceipt({id,wireId,recipient,nodeId,privateKey}) {
  if (!validNodeId(nodeId) || privateKey?.asymmetricKeyType !== 'ed25519') throw new Error('invalid receipt signing identity');
  const fields = {id,wireId,nodeId,recipient};
  return {receiptVersion:1,nodeId,recipient,signature:sign(null,bytes(fields),privateKey).toString('base64url')};
}
export function verifyStorageReceipt(json,{id,wireId,recipient,nodeId,publicKey}) {
  if (!json || json.receiptVersion !== 1 || !validNodeId(nodeId) || publicKey?.asymmetricKeyType !== 'ed25519') return false;
  if (json.id !== id || json.wireId !== wireId || json.nodeId !== nodeId || json.recipient !== recipient ||
      json.stored !== true || json.delivery !== 'native' || json.auth !== 'hmac-v1') return false;
  if (typeof json.signature !== 'string' || !/^[A-Za-z0-9_-]{86}$/.test(json.signature)) return false;
  try { return verify(null,bytes({id,wireId,nodeId,recipient}),publicKey,Buffer.from(json.signature,'base64url')); } catch { return false; }
}
