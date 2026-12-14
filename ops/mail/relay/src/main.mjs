import { createServer } from 'node:http';
import { join } from 'node:path';
import { LeaseAuthority } from './native-lease.mjs';
import { loadConfig } from './config.mjs';
import { RelayStore } from './store.mjs';
import { MailboxStore } from './mailbox.mjs';
import { MoxClient } from './mox-client.mjs';
import { createLogger } from './logger.mjs';
import { createRelay } from './app.mjs';
import { NativeOutbox } from './native-outbox.mjs';
import { deliverOutboxJob } from './native-delivery.mjs';

const logger = createLogger();
let config;
try {
  config = loadConfig();
} catch (err) {
  // Config errors name the missing setting only; no values are printed.
  process.stderr.write(`aift-mail-relay: configuration error: ${String(err?.message || err).slice(0, 200)}\n`);
  process.exit(78);
}
const store = new RelayStore({ dir: config.stateDir, hashKey: config.hashKey });
const mailbox = new MailboxStore({ dir: config.mailboxDir, retentionMs: config.mailboxRetentionMs, key: config.mailboxKey });
const mox = new MoxClient(config.mox);
const outbox = config.outboxDir ? new NativeOutbox({
  dir: config.outboxDir,
  key: config.outboxKey,
  maxRecords: config.outboxMaxRecords,
  retentionMs: config.outboxRetentionMs,
  now: () => Date.now(),
}) : null;
const leaseAuthority = config.requireLeases ? new LeaseAuthority({
  path: join(config.stateDir, 'native-lease.sqlite'), nodeId: config.receiptNodeId,
  privateKey: config.receiptPrivateKey, peers: config.leasePeers,
}) : null;
const leaseIdentity = config.requireLeases ? { nodeId: config.receiptNodeId, privateKey: config.receiptPrivateKey } : null;
const deliverJob = (envelope, meta) => deliverOutboxJob(envelope, meta, { routes: config.nativeRoutes, leaseIdentity, enabled: () => !relay.isDisabled() });
const relay = createRelay({ config, store, mox, logger, mailbox, outbox, deliverJob, leaseAuthority });
const server = createServer(relay.handler);
server.requestTimeout = 15000;
server.headersTimeout = 10000;
server.listen(config.port, config.listenHost, () => {
  logger.log('start', {
    listen: `${config.listenHost}:${config.port}`,
    disabled: relay.isDisabled(),
    mailbox: mailbox.enabled,
    nativeRoutes: config.nativeRoutes.length,
  });
});
const timer = setInterval(() => {
  relay.sweep();
  mailbox.prune();
}, 60 * 1000);
timer.unref();
let outboxTimer = null;
let cleanupTimer = null;
if (outbox) {
  const drain = () => outbox.drainOnce({ deliver: deliverJob, maxJobs: 10, enabled: () => !relay.isDisabled() }).catch((err) => logger.log('outbox_drain_error', { message: String(err?.message || err).slice(0, 200) }));
  drain();
  outboxTimer = setInterval(drain, config.outboxIntervalMs);
  cleanupTimer = setInterval(() => {
    try { outbox.cleanup(); } catch (err) { logger.log('outbox_cleanup_error', { message: String(err?.message || err).slice(0, 200) }); }
  }, 60 * 1000);
  outboxTimer.unref();
  cleanupTimer.unref();
}
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => {
    clearInterval(timer);
    if (outboxTimer) clearInterval(outboxTimer);
    if (cleanupTimer) clearInterval(cleanupTimer);
    server.close(() => { store.save(); process.exit(0); });
    setTimeout(() => process.exit(0), 5000).unref();
  });
}
