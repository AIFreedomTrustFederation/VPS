# V77 — AIFT Sovereign Cloud: remote-first commissioning

Status: source candidate, not deployed. The phone is a client, not the cloud host.
The existing intended deployment target is https://vps.aifreedomtrust.com.
No new DNS, billing, host provisioning or public route is authorized by this change.

## Architecture

Reuse VPS #71 (verified origin, gateway, encrypted storage, release ingestion),
AIFT-OS (job lifecycle and authorization), Hermes (bounded workers), AIFT-Forge
(artifact provenance), Federation Identity/Genesis (future individual identities)
and existing application services. Do not duplicate schedulers or identity stores.
First delivery is a single-operator private preview; later deliver tenant-isolated
workspaces, quotas, service registry, durable queues, delegated job execution,
artifact and secret management, model hosting, and independently operated nodes.

Android opens the configured HTTPS console through the system browser after a
size-limited, no-redirect, certificate-validated status probe. No Termux startup,
local WebView, token storage, trust override or local fallback. Existing local
scripts remain available separately. The status marker reports only explicit
operator preview configuration; not health, deployment, isolation or identity
acceptance. The previous shared dashboard token is not multi-tenant IAM.

## Commissioning gates (all required)

1. Reconcile actual authorized VPS inventory and host access through the existing
   deploy workflow, pinned SSH host keys, approved secrets and main-only deploy
   switch. Do not paste credentials into issues/chat. Use dedicated unprivileged
   workload identities, isolated disks and bounded resources.
2. Before public exposure, audit every server-rendered page and API read/write;
   existing dashboard proxy allows many unauthenticated reads. Put the whole
   operator console behind a separately verified private access gateway, except
   the minimal status marker. Keep internal health/registry/storage RPC and
   local execution endpoints inaccessible from the public internet. Verify TLS,
   forwarded header sanitization and no bypass to the origin. Keep
   AIFT_ENABLE_LOCAL_EXEC_ROUTES unset. Configure the existing dashboard token
   privately. Do not set AIFT_CLOUD_OPERATOR_PREVIEW=true until these checks pass.
3. Build/deploy exact accepted main commit using existing deploy workflow;
   verify loopback health, HTTPS certificate and external marker, authenticated
   sign-in and unauthorized access denial from outside the host. Record revision,
   rollback target, service logs and actual browser tests. Explicitly verify
   that a phone with Termux stopped can open the remote console.
4. Independently verify rollback, persistent backup/restore and workload
   isolation. Keep production credentials out of browser storage and APK.
5. Replace shared operator token with existing Federation Identity integration
   (individual sessions, scoped roles, revocation and tenant isolation). Add
   actual job lifecycle and proof of execution before enabling cloud actions.
   No claim of public multi-tenant service until independent acceptance.

No new host credentials or actual remote service verification were available in
this source increment. Existing deployment workflow may require a provisioned
host and Docker; native #71 components need their own commissioning. Preserve
the current route and fallback until verified authorization. Do not confuse
green PR builds or a status marker with production service availability.
