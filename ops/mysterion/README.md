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
| Persistent Linux, not Termux | the script refuses Termux and Cloud Shell as hosts |
| A regular, non-root account | the script refuses root |
| `curl`, `python3` | Hermes installer and the script's own checks |
| systemd user session with linger | `hermes gateway install/start` runs as a user service that must survive logout and reboot |
| Loopback port 9120 | the Hermes webapp listens on `127.0.0.1:9120` only |
| An HTTPS route (existing reverse proxy, or Tailscale Serve) | only for the mobile app; optional at commissioning |
| Optional: `gh`, `rclone` | GitHub checks; Drive report delivery (the new launcher keeps reports local) |

`gcloud` is not needed on the new host.

## Options compared

| Option | Fits Mysterion's needs | Cost and weight | Verdict |
|---|---|---|---|
| **Incus** (Linux Containers, Apache-2.0) | system containers run real systemd with user sessions; full VMs with `--vm`; cloud-init built in | one daemon on any Linux box; the same instance moves between machines with `incus copy`/`incus export` | **picked** |
| Proxmox VE | yes | needs a dedicated bare-metal machine and its own web stack | heavier than needed for one agent |
| k3s / Kubernetes | poor: Hermes expects a systemd user service, not a pod | large control plane | no |
| Docker on a self-hosted box | poor: systemd inside Docker is fragile; VPS's native ops already avoid Docker | light | no |
| Phone (Termux node in VPS `ops/network/termux`) | no: no systemd, and the script refuses Termux | free | keep the phone as a node, not Mysterion's host |
| A VM manager written natively in VPS | possible in time | months of work re-doing what Incus already does safely | no; VPS drives Incus instead |

So the native VPS part is the tooling below, and Incus is the open source layer
it drives. Any plain Linux server you control (home machine, rented bare metal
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

Tests: `npm run test:mysterion` (40 tests, no network, no Incus needed; the launcher tests use a fake target that really stages, checks and runs the copy).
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
