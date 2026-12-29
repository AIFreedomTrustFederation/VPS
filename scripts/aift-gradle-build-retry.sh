#!/usr/bin/env bash
# Retry only a demonstrated Maven Central or its Google mirror rate limit during Gradle classpath resolution.
set -Eeuo pipefail
log="$(mktemp)"
trap 'rm -f "$log"' EXIT
for attempt in 1 2 3; do
  printf 'Android build attempt %s/3\n' "$attempt"
  set +e
  gradle --no-daemon --max-workers=2 --console=plain assembleDebug 2>&1 | tee "$log"
  statuses=("${PIPESTATUS[@]}")
  set -e
  if [ "${statuses[1]}" -ne 0 ]; then exit "${statuses[1]}"; fi
  rc="${statuses[0]}"
  if [ "$rc" -eq 0 ]; then exit 0; fi
  if [ "$attempt" -eq 3 ] ||
     ! grep -Fq "Could not resolve all artifacts for configuration ':classpath'." "$log" ||
     ! grep -Eq "https://(repo\.maven\.apache\.org|maven-central\.storage-download\.googleapis\.com)/.*Received status code 429 from server:" "$log" ||
     grep -E 'Received status code [0-9]+' "$log" | grep -Ev 'Received status code 429 from server:' >/dev/null; then
    exit "$rc"
  fi
  delay=$((30 * attempt))
  printf 'Maven Central rate limit; backing off %s seconds before retry.\n' "$delay"
  sleep "$delay"
done
exit 1
