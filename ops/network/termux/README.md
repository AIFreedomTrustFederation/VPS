# Federation network node on Termux (native, no Docker, no root)

`aift-network-termux.sh` runs the Federation's private file network on an Android phone in
Termux. It is the native counterpart of [`ops/network`](../README.md): the same Kubo/libp2p
private swarm that `ops/storage` uses as its content-addressed layer, with the same rules as
`ops/network/start.sh`. It does not start a second storage daemon, scheduler or identity database.

- Kubo comes from Termux's own package (`pkg install kubo`). Tested with 0.42.0 (what Termux's
  stable repo served on 2026-12-28) and 0.43.2 (the pin in `ops/network` and `ops/compose`). The
  script warns on any other version.
- Private swarm key (pnet, `LIBP2P_FORCE_PNET=1`), created once, mode 0600, never printed.
- No public bootstrap, no DHT (`Routing.Type none`), no mDNS, no relay, no NAT port mapping.
- Kubo RPC on `127.0.0.1` only; gateway disabled. The swarm port listens on the local network,
  where only nodes with the key can connect.
- A node joins only through an invite file made on a node already in the network. The joining
  node keeps the inviter as an approved peer (`Peering.Peers`) and reconnects to it on its own.
- State lives under the VPS runtime contract: `~/.aift-<NODE_NAME>/network`, heartbeats in
  `~/.aift-<NODE_NAME>/heartbeats/<NODE_NAME>-network.json`, node cards through
  `scripts/aift-node-card.sh` (now with optional `swarm=` and `network=` lines).

This is a test and file-sharing node. It holds no Cloudflare token, no release signing key and no
tenant data. Everything shared is readable by every node that holds the swarm key, so share only
nonsensitive files until the encrypted object API in `ops/storage` is wired to it.

## First node (the phone that stays on)

Paste this into Termux. It is safe to paste as one block: `pkg` never reads the pasted lines.

```sh
pkg install -y git </dev/null
git clone https://github.com/AIFreedomTrustFederation/VPS.git ~/aift-vps
cd ~/aift-vps && bash ops/network/termux/aift-network-termux.sh setup
```

`setup` installs Kubo and termux-services, runs `selftest`, creates the node and its network key,
runs the node under termux-services (which restarts it if it stops), writes the Termux:Boot script,
and prints `status`. Running it again keeps the existing node.

`selftest` runs two temporary nodes on the same device in throwaway state: it moves a file between
them, pins it, stops one and reads it from the other, and checks that a node with a different key
is refused. It never touches the real node.

`NODE_NAME` defaults to `sacramento-node-001`, the same default as the Termux mail scripts, so the
network sits beside mail in `~/.aift-sacramento-node-001`. Mail uses ports 8787, 1025, 1080, 1081,
1993 and 8789; this node uses 4001 (swarm) and 5001 (loopback RPC).

## Staying on after a restart

`setup` already does both parts. To do them by hand: `service-install` puts the node under
termux-services and starts it; `autostart` writes `~/.termux/boot/50-aift-network-<NODE_NAME>`.
Once the service runs the node, use `sv down aift-network` / `sv up aift-network`, not `stop`/`start`.

Start at boot needs the Termux:Boot app from the same store as Termux (F-Droid or GitHub), opened
once. Android may still stop Termux to save battery; set Termux and Termux:Boot to "Unrestricted"
battery use in Android settings.

## Adding another node

On a node already in the network (Wi-Fi on, node running):

```sh
bash ops/network/termux/aift-network-termux.sh invite ~/aift-invite.txt
```

Copy that file to the new device privately, because it holds the network key: for example over
USB, or with `scp` between the two Termux homes. Don't put it in shared storage (`~/storage/shared`,
`/sdcard`), where other apps can read it whatever its permissions say, and don't send it through a
chat app. Then on the new device:

```sh
cd ~/aift-vps && NODE_NAME=termux-node-002 bash ops/network/termux/aift-network-termux.sh setup ~/aift-invite.txt
rm ~/aift-invite.txt
```

Both nodes print the same network ID. The new device can be another phone in Termux or any Linux
machine with Kubo installed (the script runs there too, without `pkg` or termux-services).

If `invite` cannot see the Wi-Fi address (Android 11 and later limit what apps can read about
network interfaces), set it yourself: `AIFT_NETWORK_LAN_IP=192.168.x.y bash ... invite FILE`.

## Sharing a file

```sh
bash ops/network/termux/aift-network-termux.sh add ~/test.txt          # prints the CID
bash ops/network/termux/aift-network-termux.sh get <CID> ~/copy.txt     # on another node
bash ops/network/termux/aift-network-termux.sh peers
```

`get` pins what it fetches, so the file stays on that node when the first node is off.

## Limits (not claimed)

- Tested with real Kubo 0.42.0 and 0.43.2 daemons and real runit (termux-services 0.13 scripts) in a
  Linux sandbox that imitates Termux. First real-phone run (2026-12-28) found the pasted-block,
  Kubo 0.42.0 and termux-services gaps fixed here. Termux:Boot, Android battery limits and Android 11+
  address limits are still untested on a phone.
- Nodes reach each other on the same local network. Nodes on mobile data or behind different
  routers need a reachable address or tunnel, which is not built here.
- No per-node revocation: everyone with the key is in. Rotating the key means a new network.
- `Datastore.StorageMax` is a soft limit, not a disk quota.
- Same-device or same-LAN tests are not geographic redundancy.

## Stop

```sh
bash ops/network/termux/aift-network-termux.sh stop    # or: sv down aift-network
```

Stopping keeps the node's data and key. Nothing here deletes them.
