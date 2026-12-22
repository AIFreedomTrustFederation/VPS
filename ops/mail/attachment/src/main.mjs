// Entrypoint for the separate authenticated attachment submission service.
import { createAttachmentServer } from './server.mjs';
import { MoxWebApiTransport, SmtpLoopbackTransport } from './transport.mjs';

const port = Number(process.env.ATTACHMENT_PORT || 8788);
const host = process.env.ATTACHMENT_LISTEN_HOST || '127.0.0.1';
const dataDir = process.env.ATTACHMENT_DATA_DIR;
const credentialsFile = process.env.ATTACHMENT_CREDENTIALS_FILE || null;
const tokenFile = process.env.ATTACHMENT_TOKEN_FILE || null;
const principal = process.env.ATTACHMENT_PRINCIPAL || null;
const allowedRecipients = process.env.ATTACHMENT_ALLOWED_RECIPIENTS
  ? new Set(process.env.ATTACHMENT_ALLOWED_RECIPIENTS.split(',').map((s) => s.trim().toLowerCase()).filter(Boolean))
  : null;

let transport = null;
if (process.env.MOX_WEBAPI_URL && process.env.MOX_WEBAPI_LOGIN && process.env.MOX_WEBAPI_PASSWORD) {
  transport = new MoxWebApiTransport({
    baseUrl: process.env.MOX_WEBAPI_URL,
    login: process.env.MOX_WEBAPI_LOGIN,
    password: process.env.MOX_WEBAPI_PASSWORD,
  });
} else if (process.env.ATTACHMENT_SMTP_PORT) {
  transport = new SmtpLoopbackTransport({
    host: process.env.ATTACHMENT_SMTP_HOST || '127.0.0.1',
    port: Number(process.env.ATTACHMENT_SMTP_PORT),
    helo: process.env.ATTACHMENT_SMTP_HELO || 'localhost',
  });
}

const { server } = await createAttachmentServer({
  dataDir,
  credentialsFile,
  tokenFile,
  principal,
  allowedRecipients,
  transport,
});
server.listen(port, host, () => {
  console.error(`aift-mail-attachment listening on ${host}:${port}`);
});
