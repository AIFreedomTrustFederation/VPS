// Worker entry: fetch (signed outbound), email (Email Routing inbound), scheduled (prune).
// Bindings (wrangler.jsonc): DB (D1), EMAIL (send_email). Secrets: MAIL_RELAY_HMAC_SECRET,
// optional MAIL_RELAY_HMAC_SECRET_NEXT, MAIL_RELAY_HASH_KEY.
import { loadConfig } from './config.mjs';
import { createRelay } from './relay.mjs';
import { handleInbound } from './inbound.mjs';
import { pruneState } from './store.mjs';

// Logs carry only counts, status words and a 12-char recipient hash prefix.
const log = (event, fields) => console.log(JSON.stringify({ event, ...fields }));

export default {
  async fetch(request, env) {
    let relay;
    try {
      relay = createRelay({ config: loadConfig(env), db: env.DB, email: env.EMAIL, log });
    } catch (err) {
      log('config_error', { reason: String(err && err.message ? err.message : err).slice(0, 120) });
      return new Response(JSON.stringify({ error: 'misconfigured' }), { status: 500, headers: { 'content-type': 'application/json' } });
    }
    return relay.fetch(request);
  },

  async email(message, env) {
    return handleInbound(message, env, { log });
  },

  async scheduled(_controller, env) {
    await pruneState(env.DB, Date.now());
  },
};
