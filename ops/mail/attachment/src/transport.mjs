// Attachment MIME transport adapters for Federation Mail.
// Connects verified content-addressed attachment bytes to:
//   1. MoxWebApiTransport (reusing ops/mail/relay/src/mox-client.mjs over loopback)
//   2. SmtpLoopbackTransport (raw RFC 5322 multipart/mixed over real SMTP)
import { createConnection } from 'node:net';
import { MoxClient, MoxError } from '../../relay/src/mox-client.mjs';
import { buildMultipartMime } from './mime.mjs';

const LOOPBACK_HOSTS = new Set(['127.0.0.1', '::1', 'localhost']);

export class TransportError extends Error {
  constructor(reason, { transient = true, status = 0 } = {}) {
    super(reason);
    this.name = 'TransportError';
    this.reason = reason;
    this.transient = transient;
    this.status = status;
  }
}

export class MoxWebApiTransport {
  constructor({ baseUrl, login, password, timeoutMs = 15000, fetchImpl = globalThis.fetch }) {
    this.client = new MoxClient({ baseUrl, login, password, timeoutMs, fetchImpl });
  }

  async send({ from, to, subject, text, attachment, deliveryId, receiptId, principal }) {
    try {
      const result = await this.client.sendWithAttachments({
        from: typeof from === 'string' ? { name: '', address: from } : from,
        to,
        subject,
        text,
        relayId: deliveryId,
        headers: [
          ['X-AIFT-Attachment-Receipt', receiptId],
          ['X-AIFT-Attachment-SHA256', attachment.sha256],
          ['X-AIFT-Principal', principal],
        ],
        attachments: [{
          name: attachment.fileName,
          contentType: attachment.contentType,
          data: attachment.data,
        }],
      });
      return {
        transport: 'mox-webapi',
        queueMsgId: result.queueMsgId,
        messageId: result.messageId,
      };
    } catch (err) {
      if (err instanceof MoxError) {
        const transient = err.reason !== 'mox_rejected' && err.status !== 400;
        throw new TransportError(err.reason, { transient, status: err.status });
      }
      throw new TransportError('mox_transport_error', { transient: true });
    }
  }
}

function dotStuff(buffer) {
  const text = buffer.toString('latin1').replace(/\r?\n/g, '\r\n');
  const stuffed = text.replace(/(^|\r\n)\./g, '$1..');
  return Buffer.from(`${stuffed}\r\n.\r\n`, 'latin1');
}

export class SmtpLoopbackTransport {
  constructor({ host = '127.0.0.1', port, helo = 'localhost', auth = null, timeoutMs = 15000, allowNonLoopback = false } = {}) {
    if (!allowNonLoopback && !LOOPBACK_HOSTS.has(host)) {
      throw new Error('smtp_transport_must_be_loopback');
    }
    if (!Number.isInteger(port) || port <= 0 || port > 65535) {
      throw new Error('smtp_port_invalid');
    }
    this.host = host;
    this.port = port;
    this.helo = helo;
    this.auth = auth;
    this.timeoutMs = timeoutMs;
  }

  async send({ from, to, subject, text, attachment, deliveryId, receiptId, principal }) {
    const fromAddr = typeof from === 'string' ? from : from?.address;
    if (!fromAddr) throw new TransportError('from_address_required', { transient: false });

    const built = buildMultipartMime({
      from,
      to,
      subject,
      text,
      headers: [
        ['X-AIFT-Delivery-ID', deliveryId],
        ['X-AIFT-Attachment-Receipt', receiptId],
        ['X-AIFT-Attachment-SHA256', attachment.sha256],
        ['X-AIFT-Principal', principal],
      ],
      attachments: [{
        fileName: attachment.fileName,
        contentType: attachment.contentType,
        data: attachment.data,
      }],
    });

    return new Promise((resolve, reject) => {
      const socket = createConnection({ host: this.host, port: this.port });
      let buffer = '';
      let settled = false;
      const waiters = [];

      const fail = (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        socket.destroy();
        reject(err);
      };
      const done = (value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        socket.end();
        resolve(value);
      };

      const timer = setTimeout(() => {
        fail(new TransportError('smtp_timeout', { transient: true }));
      }, this.timeoutMs);

      function pump() {
        while (waiters.length > 0) {
          const lines = [];
          let pos = 0;
          let complete = false;
          while (true) {
            const nl = buffer.indexOf('\n', pos);
            if (nl < 0) break;
            const line = buffer.slice(pos, nl).replace(/\r$/, '');
            pos = nl + 1;
            lines.push(line);
            if (/^\d{3} /.test(line)) {
              complete = true;
              break;
            }
          }
          if (!complete) break;
          buffer = buffer.slice(pos);
          const last = lines[lines.length - 1];
          const code = Number(last.slice(0, 3));
          const waiter = waiters.shift();
          waiter.resolve({ code, text: lines.join('\n') });
        }
      }

      socket.on('data', (chunk) => {
        buffer += chunk.toString('latin1');
        pump();
      });
      socket.on('error', (err) => {
        fail(new TransportError(`smtp_socket_${err.code || 'error'}`, { transient: true }));
      });
      socket.on('close', () => {
        if (!settled) fail(new TransportError('smtp_closed_early', { transient: true }));
      });

      const nextReply = () => new Promise((res) => { waiters.push({ resolve: res }); pump(); });
      const cmd = async (line, expectedMin, expectedMax) => {
        socket.write(`${line}\r\n`, 'latin1');
        const rep = await nextReply();
        if (rep.code < expectedMin || rep.code > expectedMax) {
          const transient = rep.code >= 400 && rep.code < 500;
          throw new TransportError(`smtp_code_${rep.code}`, { transient, status: rep.code });
        }
        return rep;
      };

      (async () => {
        const greet = await nextReply();
        if (greet.code !== 220) throw new TransportError(`smtp_greeting_${greet.code}`, { transient: greet.code >= 400 && greet.code < 500, status: greet.code });
        await cmd(`EHLO ${this.helo}`, 200, 299);
        if (this.auth && this.auth.user && this.auth.password) {
          const token = Buffer.from(`\0${this.auth.user}\0${this.auth.password}`, 'utf8').toString('base64');
          await cmd(`AUTH PLAIN ${token}`, 200, 299);
        }
        await cmd(`MAIL FROM:<${fromAddr}>`, 200, 299);
        await cmd(`RCPT TO:<${to}>`, 200, 299);
        await cmd('DATA', 354, 354);
        socket.write(dotStuff(built.raw));
        const dataReply = await nextReply();
        if (dataReply.code < 200 || dataReply.code > 299) {
          const transient = dataReply.code >= 400 && dataReply.code < 500;
          throw new TransportError(`smtp_data_${dataReply.code}`, { transient, status: dataReply.code });
        }
        try { await cmd('QUIT', 200, 299); } catch { /* ignore quit errors after acceptance */ }
        done({
          transport: 'smtp',
          smtpCode: dataReply.code,
          smtpResponse: dataReply.text,
          messageId: built.messageId,
          rawBytes: built.raw.length,
        });
      })().catch(fail);
    });
  }
}
