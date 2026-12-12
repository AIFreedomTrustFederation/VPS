import { cookies } from 'next/headers';
import { redirect } from 'next/navigation';
import { SESSION_COOKIE, validSessionValue } from '@/lib/api-auth-policy';
import { cloudStatus } from '@/lib/cloud-status';

export const dynamic = 'force-dynamic';

export default async function CloudPage() {
  if (cloudStatus(process.env).status !== 200) {
    return <main className="page"><h1>AIFT Cloud unavailable</h1><p>Remote operator preview has not been configured.</p></main>;
  }
  const jar = await cookies();
  const token = process.env.AIFT_DASHBOARD_TOKEN || '';
  if (!validSessionValue(jar.get(SESSION_COOKIE)?.value || '', token)) {
    redirect('/login?next=/cloud');
  }
  return <main className="page">
    <section className="hero">
      <p className="eyebrow">AI Freedom Trust Federation</p>
      <h1>AIFT Sovereign Cloud</h1>
      <p className="lead">Authenticated remote operator preview. The cloud service is configured; workload execution and tenant services are not enabled.</p>
    </section>
    <section className="card metric">
      <span>Session</span><strong>Authenticated</strong>
      <p>Compute, storage, application deployment and AI jobs remain unavailable until their own acceptance gates pass.</p>
      <a href="/login?next=/cloud">Manage operator session</a>
    </section>
  </main>;
}
