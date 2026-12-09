#!/bin/sh
# Run as the unprivileged host UID. Never expose Kubo's administrative API.
set -eu
umask 077
test "$(id -u)" -ne 0
test "${LIBP2P_FORCE_PNET:-}" = 1
test -s /run/aift/swarm.key
# Only initialized, dedicated module data directories are supported.
if [ -e "$IPFS_PATH/swarm.key" ]; then
  cmp -s /run/aift/swarm.key "$IPFS_PATH/swarm.key" || {
    echo 'Existing swarm key differs; stop and use an authorized migration.' >&2
    exit 1
  }
else
  cp /run/aift/swarm.key "$IPFS_PATH/swarm.key"
  chmod 600 "$IPFS_PATH/swarm.key"
fi
if [ ! -f "$IPFS_PATH/config" ]; then
  ipfs init --empty-repo >/dev/null
fi
# Apply before daemon startup; this is an isolated lab, not an existing Kubo repo.
ipfs config --json AutoConf.Enabled false
ipfs config --json Bootstrap '[]'
ipfs config --json Routing.Type '"none"'
ipfs config --json Discovery.MDNS.Enabled false
ipfs config --json Swarm.DisableNatPortMap true
ipfs config --json Addresses.Swarm '["/ip4/0.0.0.0/tcp/4001"]'
ipfs config Addresses.API /ip4/127.0.0.1/tcp/5001
ipfs config --json Addresses.Gateway '[]'
ipfs config --json Gateway.NoFetch true
ipfs config Datastore.StorageMax 128MB
exec ipfs daemon
