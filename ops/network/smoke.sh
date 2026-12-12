#!/usr/bin/env bash
# Real two-container test, NOT physical two-node acceptance.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
[[ "$(id -u)" != 0 ]] || { echo 'Run as non-root.' >&2; exit 1; }
[[ "${AIFT_KUBO_IMAGE_DIGEST:-}" =~ ^sha256:[a-f0-9]{64}$ ]] || { echo 'Set verified image digest.' >&2; exit 1; }
command -v docker >/dev/null
docker compose version >/dev/null
root="$(mktemp -d "${TMPDIR:-/tmp}/aift-network-smoke.XXXXXXXX")"
export AIFT_NETWORK_ROOT="$root" AIFT_NETWORK_UID="$(id -u)" AIFT_NETWORK_GID="$(id -g)"
project="aift-network-smoke-$(basename "$root" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
dc=(docker compose -p "$project" -f compose.yml --profile lab)
started=0
cleanup() {
  if [[ "$started" == 1 ]]; then
    if ! "${dc[@]}" down --timeout 10 >/dev/null; then
      echo 'Cleanup failed; isolated lab state retained.' >&2
      return 1
    fi
  fi
  rm -rf -- "$root"
}
trap cleanup EXIT
python3 prepare.py "$root"
# No registry pull during test; operator imports/verifies the pinned image first.
docker image inspect "ipfs/kubo@$AIFT_KUBO_IMAGE_DIGEST" >/dev/null
"${dc[@]}" config --quiet
started=1
"${dc[@]}" up -d --pull never --wait --wait-timeout 120
run() { local node="$1"; shift; "${dc[@]}" exec -T "$node" ipfs --timeout=25s "$@"; }
a="$(run node-a id -f='<id>')"
b="$(run node-b id -f='<id>')"
[[ -n "$a" && -n "$b" && "$a" != "$b" ]]
run node-b swarm connect "/dns4/node-a/tcp/4001/p2p/$a" >/dev/null
payload="aift-network-nonsensitive-smoke-$(date +%s)-$$"
cid="$(printf '%s' "$payload" | run node-a add -Q --cid-version=1 -)"
[[ -n "$cid" ]]
run node-b pin add "$cid" >/dev/null
[[ "$(run node-b cat "$cid")" == "$payload" ]]
"${dc[@]}" stop node-a >/dev/null
[[ "$(run node-b cat "$cid")" == "$payload" ]]
"${dc[@]}" up -d --pull never --wait --wait-timeout 120 node-a
"${dc[@]}" stop node-b >/dev/null
[[ "$(run node-a cat "$cid")" == "$payload" ]]
echo 'PASS: distinct peer IDs, actual transfer, pin, retrieval after each peer stops.'
echo 'Scope: same-host containers only; no physical mesh, tenant encryption, or automatic repair acceptance.'
