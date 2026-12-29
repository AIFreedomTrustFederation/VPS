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

## Restricted operator gateway (V77.1)

`ops/cloud/operator-preview.conf` is an nginx include for a dedicated, separately
authorized TLS virtual host. It exposes only the minimal status marker publicly,
requires gateway authentication for login, session and the dedicated cloud page,
and denies all other API/admin/workload routes. The cloud page also requires a
valid dashboard session. There are two distinct credentials: a private gateway
credential and the dashboard operator token. Use a strong password hash (for
example `htpasswd -B`) in /etc/nginx/aift-cloud.htpasswd, readable only by the
required gateway account; never commit it. Rate-limit the public marker and
login at the edge, verify the actual TLS configuration and direct-origin
isolation, and require operator approval before installing the include or
switching the live host. The snippet is not a complete TLS virtual host and
must not be included in an HTTP listener. Existing local health checks remain
unmodified; detailed health is intentionally inaccessible through this gateway.
The initial authenticated page does not authorize jobs or imply live capacity.
The loopback test uses real nginx with an isolated synthetic upstream and
does not prove production TLS, host access, actual dashboard rendering, or
multi-tenant identity. Commission only after the exact host and rollback plan
are independently verified.

## V77.2 full runtime acceptance

The new `real-dashboard` CI job builds the locked Next.js application and
starts it behind real nginx with an ephemeral TLS certificate trusted only by
the test client. The test checks both authentication boundaries, actual session
creation, cookie flags, cross-origin rejection, forged-session rejection,
protected rendering and private endpoint denial. The fixture uses no production
credentials or networks. Cloud-mode sign-in/out now require the exact HTTPS
operator origin; the shared token remains a single-operator credential.
Browser logout clears the cookie, not a server-side per-session revocation.
This test does not establish public DNS, a public certificate, actual remote
host isolation, signed APK acceptance or multi-tenant identity.

## Android release boundary

PR builds produce a debug APK and checksum as an Actions artifact, with Android
package identity and cryptographic signature verification. A debug signature is
not a permanent Federation signing identity. Automatic publication of the
moving latest debug release is removed. Explicit main-only manual dispatch can
create a uniquely tagged debug draft; it cannot replace the existing latest
release. A production release requires independently verified permanent signing
key custody, a protected signing workflow, update/rollback compatibility,
artifact provenance and physical-device acceptance.

## V78.1 dependency-fetch recovery

The original Android job failed during Maven Central classpath resolution with HTTP 429, before Java compilation. The shared Gradle wrapper limits workers to two and retries at most twice, with 30/60-second backoff, only on the observed classpath rate-limit signature. Other HTTP status codes and ordinary build failures stop immediately. Existing Gradle caching and trusted repository configuration remain unchanged. Regression tests use isolated command fixtures; a real successful APK build and signature check are still required. The checksum file is portable relative to the APK directory.


## Preview origin defense in depth

When the exact operator-preview flag is enabled, the application proxy also
denies normal dashboard pages and workload/admin APIs, regardless of dashboard
bearer or session credentials. Only the preview/login, session exchange,
minimal marker, static assets and existing loopback deployment health route
remain admitted. The latter remains denied at nginx. The broader local-mode
policy is unchanged when preview is disabled. This is a second route boundary,
not a substitute for the private gateway, loopback binding, strong gateway
credentials or real host firewall acceptance. The existing runtime acceptance
now exercises direct-origin denials with synthetic valid credentials. It does
not prove physical isolation, per-session revocation, multi-tenant IAM or
production availability.


## Persistent preview sessions (V82)

The private preview now exchanges the existing operator credential for a random
host-only Secure/HttpOnly/SameSite=Strict cookie. SQLite stores only a keyed
digest and expiry, in a private directory under the existing secrets volume.
Login rotates the presented preview session; logout deletes its row before
clearing the cookie. Replays fail, other sessions remain independent, expiry is
server-enforced, and operator token rotation invalidates old cookies. Store
errors fail closed. The 256-session bound and expired-row cleanup prevent
unbounded creation. The old local-mode session cookie is not a cloud credential.
The operator must maintain the private directory and volume; do not restore a
session database from backup (revoke all by discarding the store and rotating
the operator credential before restoration). No live credential was provisioned.

This is durable session management for the existing single-operator preview,
not Federation account authentication. The current canonical website account
provider at 75f11bc4fcdd77ef8df42542b253eb190028fd70 issues audience aift-mcp and
booksmith:read/write/export scopes only. Do not accept those tokens for cloud
access. The next cross-repository contract must provide a separately scoped
cloud audience, verified stable account subject, short-lived grant exchange,
revocation/deletion checks, explicit role membership and tenant isolation.
Reuse the Federation account authority; do not copy its passwords or issue
competing accounts. No workloads or multi-user production authorization.

## V88 Federation identity read-only preview

A separate default-off relying party at https://vps.aifreedomtrust.com/cloud/federation and exact /callback uses the V88 provider candidate. Its portable transport blob b9bc90c374490e438805b0582b822c779a434f1e is identical to website #109 (not a published SDK). Keep the outer private Basic preview gate, loopback isolation and existing operator login. Configure AIFT_CLOUD_FEDERATION_ENABLED=true, separately registered CLIENT_ID, CLIENT_SECRET, RESOURCE_ID, RESOURCE_SECRET, SESSION_KEY (distinct secrets, each 32 random bytes encoded base64url), and operator membership tenant self/resource preview/cloud:workspace:read. Never commit credentials. All browser operations remain read-only except local sign-in/signout. The app's encrypted five-minute host-only cookie is separate from the operator cookie; signed ID token plus live audience/client/subject/resource scope introspection required, local signout calls token revocation. Only fixed configured-preview metadata is shown; no compute, storage, workspace execution, administrative authority or tenant service becomes available. Provider #109 must first be accepted and commissioned; actual host, DNS, secrets, outer gate, browser tests and non-author acceptance remain separate. No public SSO or production deployment claimed.
