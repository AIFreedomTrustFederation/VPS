-- D1 schema for the Federation mail Worker (state of the ported relay policy).
-- Recipients are stored ONLY as keyed hashes (HMAC-SHA256 with MAIL_RELAY_HASH_KEY).
-- No subject, body, link or address is stored for outbound mail.
CREATE TABLE IF NOT EXISTS nonces (
  nonce TEXT PRIMARY KEY,           -- sha256(hex signature); replay cache
  at    INTEGER NOT NULL            -- epoch ms
);
CREATE TABLE IF NOT EXISTS sends (
  rcpt TEXT NOT NULL,               -- keyed hash of the recipient
  at   INTEGER NOT NULL             -- epoch ms
);
CREATE INDEX IF NOT EXISTS sends_rcpt_at ON sends (rcpt, at);
CREATE TABLE IF NOT EXISTS daily (
  day TEXT PRIMARY KEY,             -- UTC YYYY-MM-DD
  n   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS suppression (
  rcpt   TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  at     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS counters (
  name TEXT PRIMARY KEY,
  n    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS control (
  key   TEXT PRIMARY KEY,           -- 'disabled' = '1' is the kill switch
  value TEXT NOT NULL
);
-- Inbound metadata only: no sender address, no subject, no body.
CREATE TABLE IF NOT EXISTS inbound (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          INTEGER NOT NULL,
  to_addr     TEXT NOT NULL,        -- our own address that received it
  from_domain TEXT NOT NULL,
  size        INTEGER NOT NULL,
  auth        TEXT NOT NULL,        -- Authentication-Results header, first 300 chars
  action      TEXT NOT NULL         -- forwarded | rejected_unknown | rejected_size | rejected_no_target
);
CREATE INDEX IF NOT EXISTS inbound_at ON inbound (at);
