# Mysterion host without Google Cloud

Mysterion is the Hermes Agent profile set up by `aift-mysterion-genesis.sh`
(kept in the owner's Drive, not in this repository). Today that script runs from
Google Cloud Shell and reuses an existing Google Compute Engine VM: it lists
running VMs with `gcloud compute instances list`, copies itself over with
`gcloud compute scp`, and commissions Mysterion there over `gcloud compute ssh`.
That VM, and the billing account behind it, is Mysterion's only Google Cloud
dependency. Nothing in VPS or c-848263 (Terraform, workflows, secrets, deploy
configs) refers to Google Cloud.

This folder replaces that VM with a host the Federation controls.

## What Mysterion needs from its host

Taken from the commissioning script itself:

| Need | Why |
|---|---|
| Persistent Linux | the Genesis script refuses Termux and Cloud Shell as hosts; on a phone the Termux scripts in [`termux/`](termux/) set Mysterion up instead |
| A regular, non-root account | the script refuses root |
| `curl`, `python3` | Hermes installer and the script's own checks |
| systemd user session with linger (Incus or Linux host) | `hermes gateway install/start` runs as a user service that must survive logout and reboot. Termux has no systemd: there the gateway runs as `hermes gateway run` under the supervisor in `termux/start.sh`, and Termux:Boot starts it again after a reboot |
| Loopback port 9120 | the Hermes webapp listens on `127.0.0.1:9120` only |
| An HTTPS route (existing reverse proxy, Tailscale Serve, or the Cloudflare Tunnel `mysterion`) | only for the mobile app; optional at commissioning. The phones use the tunnel, which sends `mysterion-agent.aifreedomtrust.com` to `127.0.0.1:9120` |
| Optional: `gh`, `rclone` | GitHub checks; Drive report delivery (the new launcher keeps reports local) |

`gcloud` is not needed on the new host.

## Options compared

| Option | Fits Mysterion's needs | Cost and weight | Verdict |
|---|---|---|---|
| **Incus** (Linux Containers, Apache-2.0) | system containers run real systemd with user sessions; full VMs with `--vm`; cloud-init built in | one daemon on any Linux box; the same instance moves between machines with `incus copy`/`incus export` | alternative: a Linux computer with Incus |
| Proxmox VE | yes | needs a dedicated bare-metal machine and its own web stack | heavier than needed for one agent |
| k3s / Kubernetes | poor: Hermes expects a systemd user service, not a pod | large control plane | no |
| Docker on a self-hosted box | poor: systemd inside Docker is fragile; VPS's native ops already avoid Docker | light | no |
| **Android phone (Termux)**, the owner's choice | yes, without systemd: `hermes gateway run` under a supervisor, Termux:Boot after reboot, Cloudflare Tunnel for HTTPS | free; the phone must stay plugged in, on Wi-Fi, with battery optimization off | **picked by the owner (Jan 1, 2027)**: see [Android phones](#android-phones-termux) |
| A VM manager written natively in VPS | possible in time | months of work re-doing what Incus already does safely | no; VPS drives Incus instead |

The owner decided on Jan 1, 2027 that Mysterion will run on his two Android
phones (one primary, one standby) through Termux and the free Cloudflare Tunnel.
Incus stays the alternative for a Linux computer. The native VPS part is the
tooling below, and Incus is the open source layer it drives. Any plain Linux server you control (home machine, rented bare metal
or a non-Google VPS) can be the Incus host; `launch.sh` also works with no Incus
at all, against any Linux host over SSH.

## Tools

```sh
# 1. On the Incus machine: print the plan (changes nothing), then create it.
python3 ops/mysterion/incus_plan.py --ssh-public-key ~/.ssh/id_ed25519.pub
python3 ops/mysterion/incus_plan.py --ssh-public-key ~/.ssh/id_ed25519.pub --apply

# 2. Inside the new host, as the mysterion user: read-only readiness check.
python3 host_check.py            # exit 0 = ready; JSON names no user, path or address

# 3. From the Incus machine: run the commissioning script, pinned to the digest
#    recorded when that script was reviewed (never one computed from the copy
#    you are about to run).
REVIEWED_SHA256=<digest from the review record of aift-mysterion-genesis.sh>
ops/mysterion/launch.sh --target incus:mysterion \
  --script ./aift-mysterion-genesis.sh --sha256 "$REVIEWED_SHA256"
#    or any Linux host:  --target ssh:mysterion@host
```

* `incus_plan.py` creates only: its own profile `aift-mysterion-<instance>` and one instance
  (default a Debian 12 system container, 2 CPUs, 4 GiB memory, 20 GiB disk,
  autostart). cloud-init makes a locked-password user with linger on and no
  password SSH. It publishes no ports and refuses to touch an instance or
  profile that already exists, since editing a shared profile would change other
  instances. It never deletes or stops anything. With `--vm` it waits for the VM
  agent before checking cloud-init. The storage pool is `default`. If `--apply`
  stops partway, the new profile stays behind and a rerun refuses until someone
  removes it on purpose (`incus profile delete aift-mysterion-<instance>`).
* `launch.sh` refuses to copy a script whose SHA-256 differs from `--sha256`.
  On the target, as the target account, it first checks that neither the real
  nor the effective uid is 0 and the account is `--user` (an SSH alias can
  still land on root), then makes
  a new private stage `~/.aift-mysterion-stage/<run id>/` (refused if it already
  exists or the parent is a symlink or not owned by the account). After the copy
  it checks the SHA-256 again on the target right before bash runs it; on a
  mismatch it removes only that stage and runs nothing. On Incus, the script
  and the report are copied as the account itself over stdin, never by Incus
  as root into the account's home. The stage is removed after the run, and the
  report stays in `--report-dir` (nothing is uploaded). The target's login
  shell must be POSIX (not csh or fish). Exit codes: the script's own (its 94
  shows as 95), 2 refused input, 3 no report came back, 4 the target refused,
  5 the target could not be reached or the copy failed.
* `host_check.py` is read-only. Port 9120 counts as free only on a clear
  refusal. If something already listens there, it fails unless you confirm the
  listener is Hermes with `--port-in-use-is-hermes`.

Tests: `npm run test:mysterion` (the Incus tooling and the Termux scripts, no network, no Incus needed; the launcher tests use a fake target that really stages, checks and runs the copy).
Not yet done: a run against a live Incus daemon and a real commissioning.

## Before the Google VM goes away

The Google Cloud billing account behind the VM was suspended on Jan 1, 2027,
and Google says it terminates the account and its projects if it isn't settled
within 30 days. A suspended project can stop its VM at any time, so save
Mysterion's non-secret state while the VM still answers. Run this on the VM as
the account that owns Mysterion:

```sh
cd ~ && tar czf mysterion-state.tgz \
  .hermes/profiles/mysterion/SOUL.md \
  .hermes/profiles/mysterion/memories \
  .hermes/profiles/mysterion/skills \
  AIFT-workspace/mysterion
tar tzf mysterion-state.tgz   # review the list before it leaves the VM
```

Then copy `mysterion-state.tgz` to the new machine. Leave sign-in and token
files behind on purpose: sign in to Nous again on the new host. Everything in
the Genesis-managed files (SOUL.md and the eight AIFT skills) can also be
rewritten by running Genesis again, so the memories and workspace are the parts
that exist only on the VM.

## A computer at home as the Incus host

Any always-on Linux computer works (Debian 13 or Ubuntu 24.04 ship Incus). As
an account with sudo on that computer:

```sh
sudo apt install incus
sudo adduser "$USER" incus-admin   # then log out and back in
incus admin init --minimal
```

Then follow the Tools section above from step 1. The instance gets no published
ports, so nothing new is exposed to the internet; the Hermes mobile app still
needs an HTTPS route (for example Tailscale Serve), which is its own approved
step. The computer has to stay on for Mysterion to answer.

## Switching Mysterion over (needs the owner's yes)

1. Pick the machine that will run Incus, and install Incus there.
2. Create the instance with `incus_plan.py --apply`, then run `host_check.py` in it.
3. Commission with `launch.sh`. Sign in to Nous again on the new host rather than
   copying credential files from the Google VM; keys and tokens stay where they are.
4. Copy over only Mysterion's non-secret state if wanted (its profile memories and
   workspace), after reviewing it.
5. Point the mobile app or HTTPS route at the new host, and confirm sign-in and a
   live reply.
6. Only then decide what happens to the Google VM and project. This tooling never
   stops, deletes or changes them, and never touches billing.

## Android phones (Termux)

The owner chose his two Android phones as Mysterion's host. One phone is the
**primary** and runs Mysterion; the other is the **standby** and takes over only
when someone switches it on by hand. Both reach the internet through the
Cloudflare Tunnel `mysterion` (free plan), which already sends
`https://mysterion-agent.aifreedomtrust.com` to `http://localhost:9120` behind
Cloudflare Access (only the owner's email gets in, with a one-time code).
Nothing here changes Cloudflare, DNS or the tunnel.

| File in `termux/` | Purpose |
|---|---|
| `setup.sh` | installs packages, Hermes Agent at a pinned release, the pinned Webapp bundle and cloudflared; creates the `mysterion` profile; restores a backup if given; sets the role |
| `start.sh` | takes a Termux wake lock and runs a supervisor that keeps the Hermes gateway and cloudflared running, restarting either if it dies |
| `stop.sh`, `status.sh` | stop everything and release the wake lock; show what is running |
| `boot.sh --install` | adds a Termux:Boot hook that starts Mysterion after a reboot, on the primary only |
| `sync.sh` | on the primary: writes a backup tarball and, if configured, pushes it to the standby over SSH |
| `restore_backup.py`, `configure_webapp.py` | helpers used by `setup.sh` |
| `pins.env` | the pinned Hermes release and Webapp layer digest |

### Before you start

* Use **Termux from F-Droid or GitHub**, not the Play Store version, which is
  unmaintained. Install **Termux:Boot** and **Termux:API** from the same source.
* The phone must be **aarch64 (arm64)** with **Android 7 (API 24) or newer**.
* Save Mysterion's state from the Google VM first (see "Before the Google VM
  goes away" above) and copy `mysterion-state.tgz` to the phone, for example
  into Termux's home with `termux-setup-storage`.
* Hermes on Termux is **flagged unstable upstream**: the official Termux APT
  package carries a "currently broken" warning, and `install.sh` refuses
  Termux. `setup.sh` therefore installs Hermes from source at the stable
  release **v1.1.3** (commit `2973acab88a1580343b65a9811748f0c3e14840f`), the
  source route that phone users have reported working, and checks the commit.
  It has not yet been run on the owner's phones.

### Install (on each phone)

```sh
termux-setup-storage          # optional, to reach Download/ from ~/storage
git clone https://github.com/AIFreedomTrustFederation/VPS.git ~/VPS
cd ~/VPS
bash ops/mysterion/termux/setup.sh --role primary --restore ~/mysterion-state.tgz
# on the second phone instead:
# bash ops/mysterion/termux/setup.sh --role standby --restore ~/mysterion-state.tgz
```

`setup.sh` refuses to run outside Termux, on a non-standard Termux prefix, on a
non-aarch64 device, below API 24, or as root. Re-running it keeps what is
already installed, and rebuilds Hermes' Python environment if a Termux upgrade
moved Python to a new version. Only `SOUL.md`, `memories/`, `skills/` and
`AIFT-workspace/mysterion` are restored, in place: the profile's `config.yaml`,
`.env` and sign-in stay as they are, and sign-in files, `.env` and tokens in an
archive are skipped. A new profile (no memories yet) takes the backup
directly; one that already has memories needs `--force-restore`. Either way,
the copies it replaces are moved to `~/.aift-mysterion/before-restore/`, not
deleted.

The Webapp bundle (`apps/desktop/dist-webapp`) is not built on the phone,
because its bundler uses native code that has crashed on Android. `setup.sh`
downloads only the layer that holds it from the official image
`nousresearch/hermes-agent:v1.1.3` (built from the same commit) and checks its
SHA-256 digest before unpacking it.

Then, on each phone, choose Mysterion's model provider and sign in yourself
(the same commands the Genesis script uses; `hermes -p mysterion` is the
Mysterion profile, not the default one):

```sh
hermes auth add nous          # if you use Nous Portal
hermes -p mysterion model
```

The scripts never write provider keys or tokens.

### Tunnel token (never stored in this repository)

1. In the Cloudflare dashboard open **Networking > Tunnels > mysterion** (older
   dashboards: Zero Trust > Networks > Tunnels) and copy the tunnel token, the
   value after `--token` in the install command shown there.
2. On the phone, save it to a private file without putting it in the shell
   history:

```sh
mkdir -p ~/.aift-mysterion && chmod 700 ~/.aift-mysterion
read -rs TOKEN && printf '%s' "$TOKEN" > ~/.aift-mysterion/cloudflared.token && unset TOKEN
chmod 600 ~/.aift-mysterion/cloudflared.token
```

`start.sh` runs `cloudflared tunnel run --token-file ~/.aift-mysterion/cloudflared.token`.
It refuses to start the tunnel if the file is missing, empty or not mode 0600,
and never prints it. Use the same tunnel on the standby, but run only one phone
at a time.

### Keep the phone awake

* Android Settings > Apps > Termux > Battery: **Unrestricted**.
* Keep the phone **plugged in** and on **Wi-Fi**.
* Open the Termux:Boot app once after installing it, so Android lets it run at boot.
* **Android 12 and newer** stop background processes they count as "phantom".
  On Android 14+, turn on Developer options and enable **Disable child process
  restrictions**. On Android 12 or 13, from a computer with adb:
  `adb shell device_config set_sync_disabled_for_tests persistent`, then
  `adb shell device_config put activity_manager max_phantom_processes 2147483647`
  and `adb shell settings put global settings_enable_monitor_phantom_procs false`.
* `start.sh --install-boot` installs `~/.termux/boot/aift-mysterion.sh`. After a
  reboot it starts Mysterion only if the phone's role is `primary` and it was not
  stopped by hand with `stop.sh` (that stop survives a reboot).

### Run

```sh
bash ops/mysterion/termux/start.sh --install-boot   # primary
bash ops/mysterion/termux/status.sh
bash ops/mysterion/termux/stop.sh
```

The gateway runs as `hermes gateway run` (there is no systemd), logs to
`~/.hermes/logs/gateway.log`, and serves the Webapp on `127.0.0.1:9120`.
cloudflared logs to `~/.aift-mysterion/logs/cloudflared.log`. The supervisor
checks both every 15 seconds.

`setup.sh` sets, in `~/.hermes/config.yaml`:

```yaml
webapp:
  enabled: true
  host: 127.0.0.1
  port: 9120
  public_url: https://mysterion-agent.aifreedomtrust.com
```

Hermes rejects requests whose `Host` header is not loopback unless that
hostname is declared, and declaring it turns on Hermes' own sign-in for
requests that arrive through the tunnel. So after Cloudflare Access, the
browser also needs a Hermes sign-in. Set one up once, for example
`hermes -p default webapp register --public-url https://mysterion-agent.aifreedomtrust.com`
after signing in to Nous Portal, or `hermes webapp password` as a fallback.
This has not been tried end to end on a phone yet.

### Standby phone and failover

The primary backs up Mysterion's non-secret state every hour and, when
configured, pushes it to the standby over SSH on the home Wi-Fi with key
authentication. The standby only stores it.

One-time setup:

```sh
# standby: start the SSH server (port 8022) now and at every boot, note the user name,
# and note the server's key fingerprint
sshd
mkdir -p ~/.termux/boot && printf '#!/data/data/com.termux/files/usr/bin/sh\nsshd\n' > ~/.termux/boot/10-sshd && chmod 700 ~/.termux/boot/10-sshd
whoami
ssh-keygen -lf "$PREFIX/etc/ssh/ssh_host_ed25519_key.pub"
# primary: make a key used only for this sync, then put its public half on the standby
ssh-keygen -t ed25519 -N '' -f ~/.aift-mysterion/standby_ed25519
cat ~/.aift-mysterion/standby_ed25519.pub
# standby: paste that line
mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
# primary: describe the standby
cat > ~/.aift-mysterion/sync.conf <<'CONF'
STANDBY_HOST=192.168.1.50
STANDBY_PORT=8022
STANDBY_USER=u0_a123
CONF
chmod 600 ~/.aift-mysterion/sync.conf
# primary: connect once by hand; answer "yes" only if the fingerprint shown matches
# the one noted on the standby (sync.sh then trusts only that key)
ssh -p 8022 -i ~/.aift-mysterion/standby_ed25519 \
  -o UserKnownHostsFile=~/.aift-mysterion/standby_known_hosts u0_a123@192.168.1.50 true
bash ops/mysterion/termux/sync.sh
```

If SSH between the phones is not possible, run `sync.sh --local` on the primary
and copy `~/.aift-mysterion/backups/mysterion-state.tgz` to the standby yourself.

Failover, by hand:

1. On the primary, run `stop.sh` and then
   `printf 'standby\n' > ~/.aift-mysterion/role`. The stop survives a reboot,
   so it won't come back on its own. If the primary is dead and never ran
   `stop.sh`, it will start itself about 20 seconds after it powers on. Before
   you power it on again, take it off Wi-Fi and mobile data (airplane mode) so
   it can't reach the tunnel, then do this step on it first.
2. On the standby, restore the latest copy:
   `python ops/mysterion/termux/restore_backup.py --backup ~/.aift-mysterion/incoming/mysterion-state.tgz --home ~ --force`.
   This replaces only SOUL.md, memories, skills and the workspace; the standby's
   own provider settings and sign-in stay.
3. On the standby, run `start.sh`. To make it start after reboots too, write
   `primary` into `~/.aift-mysterion/role` and run `start.sh --install-boot`.
4. Once step 1 is done on the old primary, it stays stopped after any reboot,
   so the two copies never run at the same time and drift apart.

cloudflared allows several connectors on one tunnel, but only one Mysterion
should be active.

### Known limits

* Hermes' Termux support is flagged unstable upstream, and this setup has not
  yet run on the owner's phones.
* Android can suspend or kill background apps even with a wake lock and
  unrestricted battery use; the phantom-process step above reduces this.
* No local voice: speech recognition needs `ctranslate2`, which has no Android
  build. No browser automation is set up on Android by this tooling.
* On Android, any app with network permission can reach `127.0.0.1`. The
  Webapp on loopback relies on Hermes' sign-in for tunnel requests and on
  Cloudflare Access in front; keep unknown apps off these phones.
* The phones are not a substitute for saving the Google VM state before it goes away.
