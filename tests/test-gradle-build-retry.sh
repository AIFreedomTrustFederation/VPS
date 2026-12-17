#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir "$TMP/bin"
cat > "$TMP/bin/gradle" <<'SH'
#!/usr/bin/env bash
n=$(cat "$COUNT"); n=$((n+1)); printf '%s\n' "$n" > "$COUNT"
case "$MODE" in
  success) exit 0 ;;
  mirror) [ "$n" -ge 2 ] && exit 0; echo "Could not resolve all artifacts for configuration ':classpath'."; echo "Could not GET 'https://maven-central.storage-download.googleapis.com/maven2/test.pom'. Received status code 429 from server: Too Many Requests"; exit 9 ;;
  recover) [ "$n" -ge 2 ] && exit 0 ;;
  compile) echo 'Compilation failed'; exit 7 ;;
  mixed) echo 'Received status code 403 from server: Forbidden' ;;
  unrelated) echo 'Received status code 429 from server: Too Many Requests'; exit 9 ;;
esac
echo "Could not resolve all artifacts for configuration ':classpath'."
echo "Could not GET 'https://repo.maven.apache.org/maven2/test.pom'. Received status code 429 from server: Too Many Requests"
exit 9
SH
cat > "$TMP/bin/sleep" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$1" >> "$DELAYS"
SH
chmod +x "$TMP/bin/"*
export PATH="$TMP/bin:$PATH" COUNT="$TMP/count" DELAYS="$TMP/delays"
for spec in 'success 0 1 ' 'recover 0 2 30' 'mirror 0 2 30' 'persistent 9 3 30,60' 'compile 7 1 ' 'mixed 9 1 ' 'unrelated 9 1 '; do
  read -r MODE expected attempts delays <<< "$spec"
  export MODE
  printf '0\n' > "$COUNT"; : > "$DELAYS"
  rc=0
  bash "$ROOT/scripts/aift-gradle-build-retry.sh" > "$TMP/log" 2>&1 || rc=$?
  [[ "$rc" == "$expected" && "$(cat "$COUNT")" == "$attempts" && "$(paste -sd, "$DELAYS")" == "$delays" ]] || { cat "$TMP/log"; exit 1; }
  printf 'PASS %s\n' "$MODE"
done
