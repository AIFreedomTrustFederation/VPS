import { createServer } from 'node:http';
import { loadConfig } from './config.mjs';
import { RelayStore } from './store.mjs';
import { MoxClient } from './mox-client.mjs';
import { createLogger } from './logger.mjs';
import { createUlpClient } from './ulp002.mjs';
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
const mox = new MoxClient(config.mox);
const ulp002Client = config.ulp002 ? createUlpClient(config.ulp002) : null;
const relay = createRelay({ config, store, mox, logger, ulp002Client });
const server = createServer(relay.handler);
server.requestTimeout = 15000;
server.headersTimeout = 10000;
server.listen(config.port, config.listenHost, () => {
  logger.log('start', { listen: `${config.listenHost}:${config.port}`, disabled: relay.isDisabled() });
});
const timer = setInterval(() => relay.sweep(), 60 * 1000);
timer.unref();
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => {
    clearInterval(timer);
    server.close(() => { store.save(); process.exit(0); });
    setTimeout(() => process.exit(0), 5000).unref();
  });
}
