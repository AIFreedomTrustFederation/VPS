#!/usr/bin/env bash
# AIFT Federation network node for Termux (native, no Docker, no root).
#
# Native Termux counterpart of ops/network (the private Kubo/libp2p swarm that
# Hermes and ops/storage use as the content-addressed layer). Same rules as
# ops/network/start.sh: private swarm key (pnet), no public bootstrap, no DHT,
# no mDNS, no gateway, Kubo RPC on loopback only. A node joins only by an
# explicit invite file from a node already in the network.
#
# This is a test and file-sharing node. It holds no Cloudflare token, no release
# signing key and no tenant data. Shared files are readable by every node that
# holds the swarm key, so share only nonsensitive test files.
#
# Usage: bash ops/network/termux/aift-network-termux.sh COMMAND [ARGS]
#   setup [INVITE]     everything in one step: install, selftest, init (or join INVITE),
#                      run under termux-services, start at boot, status
#   install            install Kubo and termux-services (Termux: pkg) and check the Kubo version
#   init               create this node's private repo and a new network key (first node)
#   invite FILE        write an invite (network key + this node's addresses) to FILE, mode 0600
#   join FILE          set up this node from an invite made on another node
#   start | stop       run or stop the node in the background (keeps a wake lock in Termux)
#   status             show peer ID, network ID, peers, storage; write a heartbeat file
#   add FILE           share a file; prints its CID and pins it here
#   get CID OUT        fetch a file from the network into OUT and pin it here
#   pin CID            keep a copy of CID on this node
#   peers              list connected Federation peers
#   card               export this node's card (scripts/aift-node-card.sh) with its swarm address
#   selftest           two temporary nodes on this device: transfer, pin, survive a stop, refuse a wrong key
#   service-install    run the node under termux-services, which restarts it if it stops
#   autostart          start the node when the phone boots (needs the Termux:Boot app)
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"

NODE_NAME="${NODE_NAME:-sacramento-node-001}"
NODE_DISPLAY="${NODE_DISPLAY:-$NODE_NAME}"
AIFT_HOME="${AIFT_HOME:-$HOME/.aift-$NODE_NAME}"
NET_HOME="${AIFT_NETWORK_HOME:-$AIFT_HOME/network}"
SWARM_PORT="${AIFT_NETWORK_SWARM_PORT:-4001}"
API_PORT="${AIFT_NETWORK_API_PORT:-5001}"
STORAGE_MAX="${AIFT_NETWORK_STORAGE_MAX:-512MB}"
# ops/network and ops/compose pin 0.43.2; Termux's stable repo served 0.42.0 on 2026-12-28.
# Both run the same config; other versions get a warning.
KUBO_SUPPORTED="${AIFT_KUBO_SUPPORTED:-0.42.0 0.43.2}"
IPFS_BIN="${AIFT_IPFS_BIN:-ipfs}"

say() { printf '[AIFT network] %s\n' "$*"; }
warn() { printf '[AIFT network] WARNING: %s\n' "$*" >&2; }
die() { printf '[AIFT network] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$NODE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "NODE_NAME must be one alphanumeric-leading name (letters, digits, . _ -)."
for p in "$SWARM_PORT" "$API_PORT"; do
  [[ "$p" =~ ^[1-9][0-9]{3,4}$ ]] && (( p > 1023 && p < 65536 )) || die "ports must be 1024-65535 (Android has no root to bind lower)."
done
[[ "$SWARM_PORT" != "$API_PORT" ]] || die "swarm and API ports must differ."
[[ "$STORAGE_MAX" =~ ^[1-9][0-9]*(MB|GB)$ ]] || die "AIFT_NETWORK_STORAGE_MAX must look like 512MB or 2GB."
[[ "$(id -u)" != 0 ]] || die "run as the normal Termux user, not root."

is_termux() { [[ -n "${TERMUX_VERSION:-}" || "${PREFIX:-}" == */com.termux/* ]] && command -v pkg >/dev/null 2>&1; }

# Every ipfs call is scoped to this node's own repo and always forces private networking.
ipfs_at() { local repo="$1"; shift; IPFS_PATH="$repo" LIBP2P_FORCE_PNET=1 "$IPFS_BIN" "$@"; }
ipfs_node() { ipfs_at "$NET_HOME/ipfs" "$@"; }

need_ipfs() {
  command -v "$IPFS_BIN" >/dev/null 2>&1 || die "Kubo is not installed. Run: bash $0 install"
}

kubo_version() { "$IPFS_BIN" version --number 2>/dev/null || "$IPFS_BIN" version | awk '{print $3}'; }

check_version() {
  local v
  v="$(kubo_version)"
  if [[ " $KUBO_SUPPORTED " == *" $v "* ]]; then
    say "Kubo $v (tested versions: $KUBO_SUPPORTED)."
  else
    warn "Kubo $v is not a tested version ($KUBO_SUPPORTED). Run selftest before relying on it, and include the version when you report results."
  fi
}

# pkg must never read the terminal: when steps are pasted as one block, apt would
# otherwise swallow the lines that follow as its input.
pkg_install() { pkg install -y "$@" </dev/null; }

ensure_dir() { mkdir -p "$1"; chmod 700 "$1"; }

key_file() { printf '%s/swarm.key' "$1"; }

valid_key_file() {
  [[ -f "$1" && ! -L "$1" ]] || return 1
  [[ "$(head -c 200 "$1" | wc -l | tr -d ' ')" == 3 ]] || return 1
  [[ "$(sed -n 1p "$1")" == "/key/swarm/psk/1.0.0/" && "$(sed -n 2p "$1")" == "/base16/" ]] || return 1
  [[ "$(sed -n 3p "$1")" =~ ^[0-9a-f]{64}$ ]]
}

new_key() {
  # Written once, 0600, never printed.
  local f="$1" hex
  [[ ! -e "$f" && ! -L "$f" ]] || die "refusing to replace an existing swarm key at $f"
  hex="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  [[ "$hex" =~ ^[0-9a-f]{64}$ ]] || die "could not read 32 random bytes"
  ( set -o noclobber; printf '/key/swarm/psk/1.0.0/\n/base16/\n%s\n' "$hex" >"$f" )
  chmod 600 "$f"
}

# Public, non-secret fingerprint so two nodes can check they are on the same network.
network_id() {
  local hex
  hex="$(sed -n 3p "$1")"
  printf 'aift-network-id-v1\n%s\n' "$hex" | sha256sum | cut -c1-16
}

# Private-network configuration, mirroring ops/network/start.sh for a native node.
configure_repo() {
  local repo="$1" swarm_port="$2" api_port="$3"
  ipfs_at "$repo" config --json AutoConf.Enabled false
  ipfs_at "$repo" config --json Bootstrap '[]'
  ipfs_at "$repo" config --json Routing.Type '"none"'
  ipfs_at "$repo" config --json Discovery.MDNS.Enabled false
  ipfs_at "$repo" config --json Swarm.DisableNatPortMap true
  ipfs_at "$repo" config --json Swarm.RelayClient.Enabled false
  ipfs_at "$repo" config --json Swarm.RelayService.Enabled false
  ipfs_at "$repo" config --json Swarm.ConnMgr.LowWater 8
  ipfs_at "$repo" config --json Swarm.ConnMgr.HighWater 32
  # With AutoConf off, these 'auto' defaults and AutoTLS only log errors on a private network.
  ipfs_at "$repo" config --json DNS.Resolvers '{}'
  ipfs_at "$repo" config --json Routing.DelegatedRouters '[]'
  ipfs_at "$repo" config --json Ipns.DelegatedPublishers '[]'
  ipfs_at "$repo" config --json AutoTLS.Enabled false
  ipfs_at "$repo" config --json Swarm.Transports.Network.Websocket false
  ipfs_at "$repo" config --json Addresses.Swarm "[\"/ip4/0.0.0.0/tcp/$swarm_port\"]"
  ipfs_at "$repo" config Addresses.API "/ip4/127.0.0.1/tcp/$api_port"
  ipfs_at "$repo" config --json Addresses.Gateway '[]'
  ipfs_at "$repo" config --json Gateway.NoFetch true
  ipfs_at "$repo" config Datastore.StorageMax "$STORAGE_MAX"
}

init_repo() {
  # init_repo REPO_PARENT SWARM_PORT API_PORT [KEY_SOURCE]
  local parent="$1" swarm_port="$2" api_port="$3" src="${4:-}" repo
  repo="$parent/ipfs"
  ensure_dir "$parent"
  if [[ -f "$repo/config" ]]; then
    [[ -f "$(key_file "$repo")" ]] || die "existing node repo at $repo has no swarm key; stop and use an authorized migration."
    if [[ -n "$src" ]] && ! cmp -s "$src" "$(key_file "$repo")"; then
      die "this node already belongs to a different network. Stop; do not overwrite an initialized node."
    fi
    say "node repo already initialized at $repo"
  else
    ensure_dir "$repo"
    if [[ -n "$src" ]]; then
      install -m 600 "$src" "$(key_file "$repo")"
    else
      new_key "$(key_file "$repo")"
    fi
    ipfs_at "$repo" init --empty-repo >/dev/null
  fi
  chmod 600 "$(key_file "$repo")"
  valid_key_file "$(key_file "$repo")" || die "invalid swarm key at $repo"
  configure_repo "$repo" "$swarm_port" "$api_port"
}

pid_file() { printf '%s/run/daemon.pid' "$1"; }

started_here() {
  # The PID file counts only if that PID is still this node's ipfs daemon (Android reuses PIDs).
  local pf pid cmdline
  pf="$(pid_file "$1")"
  [[ -f "$pf" ]] || return 1
  pid="$(cat "$pf")"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || { rm -f "$pf"; return 1; }
  cmdline="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
  if [[ "$cmdline" == *ipfs* && "$cmdline" == *daemon* ]] \
    && tr '\0' '\n' <"/proc/$pid/environ" 2>/dev/null | grep -qxF "IPFS_PATH=$1/ipfs"; then
    return 0
  fi
  rm -f "$pf"
  return 1
}

# True when a daemon is online for this repo, whether started here or by termux-services.
running_at() {
  started_here "$1" && return 0
  [[ -f "$1/ipfs/api" ]] && ipfs_at "$1/ipfs" --timeout=3s swarm peers >/dev/null 2>&1
}

start_at() {
  # start_at PARENT
  local parent="$1" repo="$1/ipfs" pf i skip
  [[ -f "$repo/config" ]] || die "no node here yet. Run init (first node) or join FILE."
  ensure_dir "$parent/run"; ensure_dir "$parent/logs"
  pf="$(pid_file "$parent")"
  if running_at "$parent"; then say "already running"; return 0; fi
  touch "$parent/logs/daemon.log"
  skip="$(wc -l <"$parent/logs/daemon.log" | tr -d ' ')"
  IPFS_PATH="$repo" LIBP2P_FORCE_PNET=1 nohup "$IPFS_BIN" daemon >>"$parent/logs/daemon.log" 2>&1 </dev/null &
  echo $! >"$pf"
  for i in $(seq 1 60); do
    # Only probe after the daemon says it is ready: an offline ipfs call would take the repo lock.
    if tail -n "+$((skip + 1))" "$parent/logs/daemon.log" | grep -q 'Daemon is ready' \
      && ipfs_at "$repo" --timeout=5s id -f='<id>' >/dev/null 2>&1; then
      return 0
    fi
    kill -0 "$(cat "$pf")" 2>/dev/null || { tail -20 "$parent/logs/daemon.log" >&2; die "daemon exited during start"; }
    sleep 1
  done
  die "daemon did not become ready in 60 s; see $parent/logs/daemon.log"
}

stop_at() {
  local parent="$1" pf pid i
  pf="$(pid_file "$parent")"
  started_here "$parent" || {
    rm -f "$pf"
    if running_at "$parent"; then die "this node is run by termux-services; use: sv down aift-network"; fi
    return 0
  }
  pid="$(cat "$pf")"
  kill "$pid" 2>/dev/null || true
  for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  rm -f "$pf"
}

need_running() { running_at "$NET_HOME" || die "node is not running. Run: bash $0 start"; }

peer_id() { ipfs_at "$1" --timeout=10s id -f='<id>'; }

lan_addrs() {
  # Non-loopback IPv4 TCP swarm addresses this node can be reached at on the local network.
  local repo="$1" id="$2"
  if [[ -n "${AIFT_NETWORK_LAN_IP:-}" ]]; then
    valid_ipv4 "$AIFT_NETWORK_LAN_IP" || die "AIFT_NETWORK_LAN_IP must be an IPv4 address"
    printf '/ip4/%s/tcp/%s/p2p/%s\n' "$AIFT_NETWORK_LAN_IP" "$SWARM_PORT" "$id"
    return 0
  fi
  ipfs_at "$repo" --timeout=10s id -f='<addrs>' 2>/dev/null | tr ' ' '\n' \
    | grep -E '^/ip4/[0-9.]+/tcp/[0-9]+/p2p/' | grep -v -E '^/ip4/(127|169\.254)\.' || true
}

cmd_install() {
  if is_termux; then
    say "installing Kubo and termux-services with pkg"
    pkg_install kubo termux-services
  else
    say "not Termux: install Kubo (tested: $KUBO_SUPPORTED) from https://github.com/ipfs/kubo/releases, then rerun."
  fi
  need_ipfs
  check_version
  [[ -n "${AIFT_IN_SETUP:-}" ]] || say "next: init on the first node, or join FILE on a node you are adding"
}

cmd_init() {
  need_ipfs; check_version
  running_at "$NET_HOME" && die "stop the node first"
  ensure_dir "$AIFT_HOME"
  init_repo "$NET_HOME" "$SWARM_PORT" "$API_PORT"
  say "node $NODE_NAME ready at $NET_HOME (network $(network_id "$(key_file "$NET_HOME/ipfs")"))"
  say "swarm key created, mode 0600, not shown."
  [[ -n "${AIFT_IN_SETUP:-}" ]] || say "next: bash $0 start"
}

cmd_invite() {
  local out="${1:-}" id addrs hex
  [[ -n "$out" ]] || die "usage: invite FILE"
  [[ ! -e "$out" ]] || die "$out already exists; choose a new file name"
  need_ipfs; need_running
  id="$(peer_id "$NET_HOME/ipfs")"
  addrs="$(lan_addrs "$NET_HOME/ipfs" "$id")"
  [[ -n "$addrs" ]] || die "could not see this device's Wi-Fi address. Set AIFT_NETWORK_LAN_IP=<this phone's Wi-Fi IPv4> and run invite again."
  hex="$(sed -n 3p "$(key_file "$NET_HOME/ipfs")")"
  (
    set -o noclobber
    {
      echo "# AIFT Federation network invite v1. It holds the private network key."
      echo "# Anyone with this file can join the network and read what it shares. Delete it after the join."
      echo "network=$(network_id "$(key_file "$NET_HOME/ipfs")")"
      echo "node=$NODE_NAME"
      while read -r a; do [[ -n "$a" ]] && echo "peer=$a"; done <<<"$addrs"
      echo "key=$hex"
    } >"$out"
  )
  chmod 600 "$out"
  say "invite written to $out (mode 0600; key not shown)."
  say "copy it to the new node privately, run join there, then delete every copy."
}

valid_ipv4() {
  [[ "$1" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || return 1
  local IFS=. o
  # shellcheck disable=SC2086
  set -- $1
  (( $# == 4 )) || return 1
  for o in "$@"; do [[ "$o" =~ ^[0-9]{1,3}$ ]] && (( 10#$o <= 255 )) || return 1; done
}

parse_invite() {
  # Prints validated "peer=" lines to stdout and writes the key to $2. Rejects anything unexpected.
  local file="$1" keyout="$2" line key="" n=0
  [[ -f "$file" ]] || die "invite file not found: $file"
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|'#'*) ;;
      network=*) [[ "${line#network=}" =~ ^[0-9a-f]{16}$ ]] || die "invalid invite: network" ;;
      node=*) [[ "${line#node=}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "invalid invite: node" ;;
      peer=*)
        [[ "${line#peer=}" =~ ^/ip4/([0-9]{1,3}\.){3}[0-9]{1,3}/tcp/[0-9]{1,5}/p2p/[1-9A-HJ-NP-Za-km-z]{46,60}$ ]] || die "invalid invite: peer address"
        valid_ipv4 "$(cut -d/ -f3 <<<"${line#peer=}")" || die "invalid invite: peer address"
        printf '%s\n' "${line#peer=}"; n=$((n + 1)) ;;
      key=*) key="${line#key=}" ;;
      *) die "invalid invite: unexpected line" ;;
    esac
  done <"$file"
  [[ "$key" =~ ^[0-9a-f]{64}$ ]] || die "invalid invite: key"
  (( n > 0 )) || die "invalid invite: no peer address"
  ( set -o noclobber; printf '/key/swarm/psk/1.0.0/\n/base16/\n%s\n' "$key" >"$keyout" )
  chmod 600 "$keyout"
  if grep -q '^network=' "$file" && [[ "$(grep '^network=' "$file" | head -1 | cut -d= -f2)" != "$(network_id "$keyout")" ]]; then
    die "invalid invite: network ID does not match its key"
  fi
}

peering_json() {
  # Builds Peering.Peers JSON from validated multiaddrs on stdin (all charset-checked).
  awk -F'/p2p/' '
    NF==2 { if (!($2 in seen)) { order[++n]=$2; seen[$2]=1 } addrs[$2]=addrs[$2] (addrs[$2]==""?"":",") "\"" $1 "\"" }
    END { printf "["; for (i=1;i<=n;i++) { id=order[i]; printf "%s{\"ID\":\"%s\",\"Addrs\":[%s]}", (i>1?",":""), id, addrs[id] } printf "]" }'
}

cmd_join() {
  local file="${1:-}" peers
  [[ -n "$file" ]] || die "usage: join FILE"
  need_ipfs; check_version
  running_at "$NET_HOME" && die "stop the node first"
  ensure_dir "$AIFT_HOME"
  JOIN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/aift-join.XXXXXXXX")"
  trap 'rm -rf -- "$JOIN_TMP"' EXIT
  peers="$(parse_invite "$file" "$JOIN_TMP/swarm.key")"
  init_repo "$NET_HOME" "$SWARM_PORT" "$API_PORT" "$JOIN_TMP/swarm.key"
  ipfs_node config --json Peering.Peers "$(printf '%s\n' "$peers" | peering_json)"
  printf '%s\n' "$peers" >"$NET_HOME/approved-peers"; chmod 600 "$NET_HOME/approved-peers"
  say "joined network $(network_id "$(key_file "$NET_HOME/ipfs")") with $(printf '%s\n' "$peers" | wc -l | tr -d ' ') approved peer address(es)."
  say "delete the invite file now: rm \"$file\""
  [[ -n "${AIFT_IN_SETUP:-}" ]] || say "next: bash $0 start"
}

connect_approved_peers() {
  # Peering keeps retrying on its own; one immediate try makes the first connection quicker.
  local f="$NET_HOME/approved-peers" a
  [[ -f "$f" ]] || return 0
  while read -r a; do
    [[ "$a" =~ ^/ip4/[0-9.]+/tcp/[0-9]+/p2p/[1-9A-HJ-NP-Za-km-z]+$ ]] || continue
    if ipfs_node --timeout=8s swarm connect "$a" >/dev/null 2>&1; then say "connected to $a"; break; fi
  done <"$f"
  return 0
}

cmd_start() {
  need_ipfs
  if command -v termux-wake-lock >/dev/null 2>&1; then termux-wake-lock || true; fi
  start_at "$NET_HOME"
  connect_approved_peers
  say "running: peer $(peer_id "$NET_HOME/ipfs"), network $(network_id "$(key_file "$NET_HOME/ipfs")"), API 127.0.0.1:$API_PORT only"
  say "log: $NET_HOME/logs/daemon.log"
}

cmd_stop() {
  stop_at "$NET_HOME"
  if command -v termux-wake-unlock >/dev/null 2>&1; then termux-wake-unlock || true; fi
  say "stopped"
}

federation_peers() { ipfs_node --timeout=10s swarm peers 2>/dev/null || true; }

write_heartbeat() {
  local status="$1" id="$2" npeers="$3" dir now
  dir="$AIFT_HOME/heartbeats"; ensure_dir "$dir"
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  [[ "$id" =~ ^[1-9A-HJ-NP-Za-km-z]*$ && "$npeers" =~ ^[0-9]+$ ]] || die "unexpected peer data"
  printf '{\n  "node_id": "%s",\n  "node_class": "phone-experimental",\n  "service": "federation-network",\n  "status": "%s",\n  "peer_id": "%s",\n  "network_id": "%s",\n  "peers": %s,\n  "kubo_version": "%s",\n  "last_seen_at": "%s"\n}\n' \
    "$NODE_NAME" "$status" "$id" "$(network_id "$(key_file "$NET_HOME/ipfs")")" "$npeers" "$(kubo_version)" "$now" \
    >"$dir/$NODE_NAME-network.json"
  chmod 600 "$dir/$NODE_NAME-network.json"
}

cmd_status() {
  need_ipfs
  [[ -f "$NET_HOME/ipfs/config" ]] || die "no node here yet. Run init or join FILE."
  if ! running_at "$NET_HOME"; then
    say "node $NODE_NAME is stopped (network $(network_id "$(key_file "$NET_HOME/ipfs")"))"
    write_heartbeat stopped "" 0
    return 0
  fi
  local id peers n
  id="$(peer_id "$NET_HOME/ipfs")"
  peers="$(federation_peers)"
  n="$(printf '%s' "$peers" | grep -c . || true)"
  say "node:     $NODE_NAME ($NODE_DISPLAY)"
  say "peer ID:  $id"
  say "network:  $(network_id "$(key_file "$NET_HOME/ipfs")")"
  say "peers:    $n"
  say "storage:  $(ipfs_node --timeout=10s repo stat --human 2>/dev/null | awk '/RepoSize/{print $2, $3}') used (soft limit $STORAGE_MAX)"
  lan_addrs "$NET_HOME/ipfs" "$id" | sed 's/^/[AIFT network] reachable: /'
  write_heartbeat "$([[ "$n" -gt 0 ]] && echo online || echo waiting-for-peers)" "$id" "$n"
  say "heartbeat: $AIFT_HOME/heartbeats/$NODE_NAME-network.json"
}

valid_cid() { [[ "$1" =~ ^(Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{20,100})$ ]]; }

cmd_add() {
  local f="${1:-}" cid
  [[ -f "$f" ]] || die "usage: add FILE"
  need_running
  cid="$(ipfs_node --timeout=120s add -Q --cid-version=1 --pin=true -- "$f")"
  say "shared $(basename "$f") as $cid (pinned on this node)"
  printf '%s\n' "$cid"
}

cmd_get() {
  local cid="${1:-}" out="${2:-}"
  valid_cid "$cid" && [[ -n "$out" ]] || die "usage: get CID OUT"
  [[ ! -e "$out" ]] || die "$out already exists"
  need_running
  GET_TMP="$(mktemp "$(dirname -- "$out")/.aift-get.XXXXXXXX")"
  trap 'rm -f -- "$GET_TMP"' EXIT
  ipfs_node --timeout="${AIFT_NETWORK_GET_TIMEOUT:-120s}" cat -- "$cid" >"$GET_TMP"
  ipfs_node --timeout=60s pin add -- "$cid" >/dev/null
  mv -- "$GET_TMP" "$out"
  say "fetched $cid into $out and pinned it on this node"
}

cmd_pin() {
  local cid="${1:-}"
  valid_cid "$cid" || die "usage: pin CID"
  need_running
  ipfs_node --timeout=120s pin add -- "$cid" >/dev/null
  say "pinned $cid on this node"
}

cmd_peers() { need_running; federation_peers; }

cmd_card() {
  need_running
  local addr
  addr="$(lan_addrs "$NET_HOME/ipfs" "$(peer_id "$NET_HOME/ipfs")" | head -1)"
  NODE_NAME="$NODE_NAME" NODE_DISPLAY="$NODE_DISPLAY" AIFT_HOME="$AIFT_HOME" \
    AIFT_NODE_SWARM="$addr" AIFT_NODE_NETWORK="$(network_id "$(key_file "$NET_HOME/ipfs")")" \
    bash "$REPO_ROOT/scripts/aift-node-card.sh" export
}

cmd_selftest() {
  # Real two-daemon test on this device, in throwaway state. Never touches the real node.
  need_ipfs
  local root ida idb payload cid got rc=0
  SELFTEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aift-network-selftest.XXXXXXXX")"
  root="$SELFTEST_ROOT"
  local pa="${AIFT_SELFTEST_PORT_BASE:-14101}"
  cleanup_selftest() {
    local n
    for n in a b c; do stop_at "$SELFTEST_ROOT/$n" 2>/dev/null || true; done
    rm -rf -- "$SELFTEST_ROOT"
  }
  trap cleanup_selftest EXIT
  say "selftest: starting two private nodes in $root"
  init_repo "$root/a" "$pa" "$((pa + 1))" >/dev/null
  init_repo "$root/b" "$((pa + 2))" "$((pa + 3))" "$(key_file "$root/a/ipfs")" >/dev/null
  start_at "$root/a"; start_at "$root/b"
  ida="$(peer_id "$root/a/ipfs")"; idb="$(peer_id "$root/b/ipfs")"
  [[ -n "$ida" && -n "$idb" && "$ida" != "$idb" ]] || die "selftest: peer IDs not distinct"
  ipfs_at "$root/b/ipfs" --timeout=20s swarm connect "/ip4/127.0.0.1/tcp/$pa/p2p/$ida" >/dev/null
  payload="aift-network-termux-nonsensitive-selftest-$(date +%s)-$$"
  cid="$(printf '%s' "$payload" | ipfs_at "$root/a/ipfs" --timeout=20s add -Q --cid-version=1 -)"
  ipfs_at "$root/b/ipfs" --timeout=25s pin add "$cid" >/dev/null
  [[ "$(ipfs_at "$root/b/ipfs" --timeout=25s cat "$cid")" == "$payload" ]] || die "selftest: transfer failed"
  say "selftest: file moved from node A to node B and is pinned on B"
  stop_at "$root/a"
  [[ "$(ipfs_at "$root/b/ipfs" --timeout=25s cat "$cid")" == "$payload" ]] || die "selftest: B lost the file when A stopped"
  say "selftest: B still serves it with A stopped"
  init_repo "$root/c" "$((pa + 4))" "$((pa + 5))" >/dev/null
  start_at "$root/c"
  if ipfs_at "$root/c/ipfs" --timeout=8s swarm connect "/ip4/127.0.0.1/tcp/$((pa + 2))/p2p/$idb" >/dev/null 2>&1; then
    rc=1; warn "selftest: a node with a different key connected"
  elif got="$(ipfs_at "$root/c/ipfs" --timeout=8s cat "$cid" 2>/dev/null)" && [[ "$got" == "$payload" ]]; then
    rc=1; warn "selftest: a node with a different key read the file"
  else
    say "selftest: a node with a different key was refused"
  fi
  (( rc == 0 )) || die "selftest FAILED"
  say "PASS: distinct peers, private transfer, pin, survives a peer stop, wrong key refused (Kubo $(kubo_version))."
  say "Scope: two processes on one device; not two physical nodes, not encrypted tenant storage."
}

service_dir() { printf '%s/var/service/aift-network' "$PREFIX"; }

# Start termux-services' runsvdir now (as a new Termux session would) and bring the node up under it.
enable_service() {
  export SVDIR="$PREFIX/var/service" LOGDIR="$PREFIX/var/log"
  command -v sv >/dev/null 2>&1 && command -v service-daemon >/dev/null 2>&1 || die "termux-services is missing. Run: bash $0 install"
  if ! sv status "$(service_dir)" >/dev/null 2>&1; then
    service-daemon start >/dev/null 2>&1 || true
  fi
  local i
  for i in $(seq 1 30); do
    # runsvdir scans every few seconds; sv answers once it supervises the service.
    if sv status "$(service_dir)" >/dev/null 2>&1; then break; fi
    sleep 1
  done
  rm -f "$(service_dir)/down"
  sv up "$(service_dir)" >/dev/null 2>&1 || die "termux-services did not pick up the node. Close Termux fully, reopen it, and run: sv-enable aift-network"
  for i in $(seq 1 60); do
    running_at "$NET_HOME" && { say "node running under termux-services (restarts on its own if it stops)"; return 0; }
    sleep 1
  done
  die "the service did not come up in 60 s; see $LOGDIR/sv/aift-network/current"
}

cmd_service_install() {
  is_termux || die "service-install is for Termux (termux-services)."
  [[ -f "$NET_HOME/ipfs/config" ]] || die "run init or join first"
  need_ipfs
  command -v sv >/dev/null 2>&1 || pkg_install termux-services
  local sdir bin
  sdir="$(service_dir)"
  bin="$(command -v "$IPFS_BIN")"
  # 'down' first, so runit does not start it while a manual daemon still holds the repo lock.
  mkdir -p "$sdir/log"
  touch "$sdir/down"
  {
    echo '#!/data/data/com.termux/files/usr/bin/sh'
    echo 'exec 2>&1'
    printf 'export IPFS_PATH=%q LIBP2P_FORCE_PNET=1\n' "$NET_HOME/ipfs"
    printf 'exec %q daemon\n' "$bin"
  } >"$sdir/run.tmp"
  chmod 700 "$sdir/run.tmp"
  mv -f "$sdir/run.tmp" "$sdir/run"
  ln -sf "$PREFIX/share/termux-services/svlogger" "$sdir/log/run"
  stop_at "$NET_HOME"
  enable_service
  say "from now on use: sv down aift-network / sv up aift-network (not start/stop)."
}

cmd_setup() {
  local invite="${1:-}"
  [[ -z "$invite" || -f "$invite" ]] || die "invite file not found: $invite"
  AIFT_IN_SETUP=1
  cmd_install
  say "running selftest (two temporary nodes, about 20 s)"
  bash "$SCRIPT_DIR/aift-network-termux.sh" selftest
  if [[ -f "$NET_HOME/ipfs/config" ]]; then
    say "node $NODE_NAME already exists; keeping it"
  elif [[ -n "$invite" ]]; then
    cmd_join "$invite"
  else
    cmd_init
  fi
  if is_termux; then
    cmd_service_install
    cmd_autostart
  else
    cmd_start
  fi
  connect_approved_peers
  cmd_status
  say "setup done."
}

cmd_autostart() {
  is_termux || die "autostart is for Termux (Termux:Boot)."
  [[ -f "$NET_HOME/ipfs/config" ]] || die "run init or join first"
  local bdir="$HOME/.termux/boot" f
  f="$bdir/50-aift-network-$NODE_NAME"
  ensure_dir "$NET_HOME/logs"
  mkdir -p "$bdir"; chmod 700 "$bdir"
  {
    echo '#!/data/data/com.termux/files/usr/bin/sh'
    echo '# Written by aift-network-termux.sh autostart. Runs once when the phone boots.'
    echo 'termux-wake-lock'
    if [[ -d "$PREFIX/var/service/aift-network" ]]; then
      echo '# termux-services supervises the node and restarts it if it stops.'
      echo '. "$PREFIX/etc/profile.d/start-services.sh"'
    else
      printf 'NODE_NAME=%q AIFT_HOME=%q AIFT_NETWORK_HOME=%q AIFT_NETWORK_SWARM_PORT=%q AIFT_NETWORK_API_PORT=%q exec bash %q start >>%q 2>&1\n' \
        "$NODE_NAME" "$AIFT_HOME" "$NET_HOME" "$SWARM_PORT" "$API_PORT" "$SCRIPT_DIR/aift-network-termux.sh" "$NET_HOME/logs/boot.log"
    fi
  } >"$f"
  chmod 700 "$f"
  say "boot script written: $f"
  say "install Termux:Boot from the same store as Termux (F-Droid or GitHub), open it once, and allow it to run in the background."
}

main() {
  local cmd="${1:-help}"; shift || true
  case "$cmd" in
    setup) cmd_setup "$@" ;;
    install) cmd_install ;;
    init) cmd_init ;;
    invite) cmd_invite "$@" ;;
    join) cmd_join "$@" ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    add) cmd_add "$@" ;;
    get) cmd_get "$@" ;;
    pin) cmd_pin "$@" ;;
    peers) cmd_peers ;;
    card) cmd_card ;;
    selftest) cmd_selftest ;;
    service-install) cmd_service_install ;;
    autostart) cmd_autostart ;;
    help|-h|--help) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//' ;;
    *) die "unknown command: $cmd (try: help)" ;;
  esac
}

main "$@"
