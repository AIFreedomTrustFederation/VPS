import { LoginClient } from './LoginClient';

export const metadata = { title: 'Sign in · AIFT Dashboard' };

export default function LoginPage() {
  return (
    <main className="page">
      <h1>Sign in</h1>
      <p>Dashboard actions (rebuilds, saving sources, node actions) need the operator token. Reading pages does not.</p>
      <LoginClient />
      {process.env.AIFT_CLOUD_FEDERATION_ENABLED === 'true' && process.env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true' ? <p><a href="/cloud/federation">Continue with Federation identity (read-only preview)</a></p> : null}
    </main>
  );
}
