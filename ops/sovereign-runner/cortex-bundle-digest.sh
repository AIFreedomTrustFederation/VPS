#!/usr/bin/env bash
# Prints one SHA-256 over every file path and content in a Cortex release bundle.
# Used to bind the verify job's accepted candidate to the publish job without
# GitHub artifact storage. Paths are sorted bytewise so the digest is stable.
# Only regular files and directories are allowed, and the bundle is size-bounded.
set -euo pipefail
dir="${1:?usage: cortex-bundle-digest.sh BUNDLE_DIR}"
max_bytes="${CORTEX_BUNDLE_MAX_BYTES:-268435456}"
test -d "$dir" && test ! -L "$dir"
cd "$dir"
# -print -quit stops at the first match without a pipe, so SIGPIPE cannot hide it.
other="$(find . ! -type f ! -type d -print -quit)"
if [ -n "$other" ]; then
  echo "release bundle contains a non-regular file: $other" >&2
  exit 1
fi
bytes="$(find . -type f -printf '%s\n' | awk '{s += $1} END {print s + 0}')"
if [ "$bytes" -gt "$max_bytes" ]; then
  echo "release bundle is $bytes bytes, over the $max_bytes byte limit" >&2
  exit 1
fi
find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1
