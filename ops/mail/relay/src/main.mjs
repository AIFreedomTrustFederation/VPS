import { createServer } from 'node:http';
import { loadConfig } from './config.mjs';
import { RelayStore } from './store.mjs';
import { MailboxStore } from './mailbox.mjs';
import { MoxClient } from './mox-client.mjs';
import { createLogger } from './logger.mjs';
import { createRelay } from './app.mjs';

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
const mailbox = new MailboxStore({ dir: config.mailboxDir, retentionMs: config.mailboxRetentionMs });
const mox = new MoxClient(config.mox);
const relay = createRelay({ config, store, mox, logger, mailbox });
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
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => {
    clearInterval(timer);
    server.close(() => { store.save(); process.exit(0); });
    setTimeout(() => process.exit(0), 5000).unref();
  });
}
