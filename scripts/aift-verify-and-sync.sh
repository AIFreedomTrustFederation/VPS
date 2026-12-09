#!/usr/bin/env bash
# aift-verify-and-sync.sh: verify Federation mail end to end, then sync (and optionally merge) the repos.
#
# Run in Termux on the founder's phone (also works on any Linux box with git, node 22+, python3, curl).
#   1. SYNC    clone the VPS and www.aifreedomtrust.com repos if missing, fetch, fast-forward local main,
#              and create/update a local tracking branch for every open PR branch. Local work is never
#              discarded: a dirty working tree stops the sync for that repo (or is stashed with --stash).
#   2. VERIFY  run every mail-related test suite on main, on each merge candidate and on FIAM-02 (and with
#              --all-prs on every PR branch), in throw-away sparse git worktrees (your checkout is not
#              touched), plus the cross-repo gateway -> relay e2e; then read-only live checks of the
#              Cloudflare DNS records and the aift-mail Worker (DNS over HTTPS and unauthenticated HTTP
#              probes). No mail is ever sent: a send attempt without the HMAC signature must be rejected.
#   3. MERGE   rehearse the merge of the candidate branches into main in a worktree, run the suites on
#              the merged result, and (only with --merge, only if EVERYTHING passed, only after you
#              type MERGE) fast-forward local main and push main. Never a force-push.
#
# Usage: aift-verify-and-sync.sh [--dry-run] [--merge] [--skip-live] [--help]
# Exit:  0 everything passed (merge done or not requested), 1 a check failed or a merge was refused, 2 usage error.
set -Eeuo pipefail

# ---------------------------------------------------------------- sanitizer (also: --sanitize filter mode)
# Removes IPv4/IPv6 addresses, device identifiers (serial, ICCID, IMEI, android_id, adb ids), long digit
# runs and credentials from everything shown or logged.
sanitize() {
  local home_re="@@NOHOME@@"
  if [ "${#HOME}" -gt 3 ]; then home_re="$(printf '%s' "$HOME" | sed -E 's/[][\.*^$+?(){}|#]/\\&/g')"; fi
  sed -E \
    -e "s/gh[pousr]_[A-Za-z0-9]{20,}/<token>/g" \
    -e "s#(https?://)[^/@ ]+@#\1<cred>@#g" \
    -e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/<ip>/g' \
    -e 's/(^|[^0-9A-Za-z:])([0-9A-Fa-f:]*::[0-9A-Fa-f:]*)([^0-9A-Za-z:]|$)/\1<ip6>\3/g' \
    -e 's/\b([0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{0,4}\b/<ip6>/g' \
    -e 's/(serial(no|number)?|ro\.serialno|android_id|imei|iccid|meid|msisdn)([=:" ]+)[A-Za-z0-9]+/\1\3<redacted>/Ig' \
    -e 's/adb-[A-Za-z0-9]+-[A-Za-z0-9]+/adb-<id>/g' \
    -e 's/\b[0-9]{15,}\b/<id>/g' \
    -e "s#${home_re}#~#g"
}
if [ "${1:-}" = "--sanitize" ]; then sanitize; exit 0; fi

# ---------------------------------------------------------------- config
ORG="${AIFT_ORG:-AIFreedomTrustFederation}"
NODE_NAME="${NODE_NAME:-sacramento-node-001}"
DATA_HOME="${AIFT_MAIL_HOME:-$HOME/.aift-$NODE_NAME/mail}"
REPOS_DIR="${AIFT_REPOS_DIR:-$HOME/aift-repos}"
GITHUB_BASE="${AIFT_GITHUB_BASE:-https://github.com}"
API_BASE="${AIFT_API_BASE:-https://api.github.com}"
VPS_DIR="${AIFT_VPS_DIR:-$REPOS_DIR/VPS}"
WWW_DIR="${AIFT_WWW_DIR:-$REPOS_DIR/www.aifreedomtrust.com}"
VPS_URL="${AIFT_VPS_URL:-$GITHUB_BASE/$ORG/VPS.git}"
WWW_URL="${AIFT_WWW_URL:-$GITHUB_BASE/$ORG/www.aifreedomtrust.com.git}"
# Branches that go to main on --merge (space separated). FIAM-02 (PR #95) is verified but not merged by default.
VPS_MERGE="${AIFT_VPS_MERGE:-feat/federation-mail-relay}"
WWW_MERGE="${AIFT_WWW_MERGE:-fiam/fiam41-email-verification}"
# The pair used for the gateway -> relay e2e.
VPS_MAIL_BRANCH="${AIFT_VPS_MAIL_BRANCH:-feat/federation-mail-relay}"
WWW_MAIL_BRANCH="${AIFT_WWW_MAIL_BRANCH:-fiam/fiam41-email-verification}"
# Branches verified in addition to main and the merge candidates (space separated).
VPS_EXTRA="${AIFT_VPS_EXTRA:-}"
WWW_EXTRA="${AIFT_WWW_EXTRA-feat/fiam-02-recovery-key}"
WORKER_URL="${AIFT_WORKER_URL:-https://aift-mail.aifreedomtrust.workers.dev}"
DOH_URL="${AIFT_DOH_URL:-https://cloudflare-dns.com/dns-query}"
DOH2_URL="${AIFT_DOH2_URL-https://dns.google/resolve}"
MAIL_DOMAIN="${AIFT_MAIL_DOMAIN:-aifreedomtrust.com}"
SUITE_TIMEOUT="${AIFT_SUITE_TIMEOUT:-900}"

MODE=dry-run; SKIP_LIVE=0; SKIP_SYNC=0; ASSUME_YES=0; STASH=0; ALL_PRS=0; EXPECT=auto; MODE_SET=""
TS_NOW="$(date +%Y%m%d-%H%M%S)"
LOG="$DATA_HOME/verify-$TS_NOW.log"
WORK=""

usage() {
  cat <<'EOF'
aift-verify-and-sync.sh  (Federation mail: verify + sync)

  --dry-run         default. Sync, verify, rehearse the merge. Changes no branch
                    other than fast-forwards of local tracking branches.
  --merge           after everything PASSES: show the plan, require you to type
                    MERGE, merge into local main and git push main (no force).
                    Pushing main starts deploy workflows (www: the gateway).
  --skip-live       skip the Cloudflare DNS / Worker checks (merge is then refused)
  --skip-sync       skip clone/fetch/fast-forward (merge is then refused)
  --all-prs         run the suites on every open PR branch, not just main,
                    the merge candidates and FIAM-02
  --stash           stash local changes (git stash push -u) instead of stopping
  --expect-locked / --expect-unlocked
                    what the live check expects of the relay kill switch. Default:
                    read MAIL_RELAY_DISABLED from the mail branch's wrangler.jsonc
  --yes             accept Termux package installs (never answers MERGE)
  --help            this text

Env: AIFT_REPOS_DIR (default ~/aift-repos), AIFT_VPS_DIR, AIFT_WWW_DIR,
     AIFT_VPS_MERGE / AIFT_WWW_MERGE (branches to merge, space separated).
Log: ~/.aift-sacramento-node-001/mail/verify-<timestamp>.log (no IPs, no device ids)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) if [ "$MODE_SET" = merge ]; then echo "--dry-run and --merge conflict" >&2; exit 2; fi; MODE=dry-run; MODE_SET=dry ;;
    --merge) if [ "$MODE_SET" = dry ]; then echo "--dry-run and --merge conflict" >&2; exit 2; fi; MODE=merge; MODE_SET=merge ;;
    --skip-live) SKIP_LIVE=1 ;;
    --skip-sync) SKIP_SYNC=1 ;;
    --all-prs) ALL_PRS=1 ;;
    --stash) STASH=1 ;;
    --expect-locked) EXPECT=disabled ;;
    --expect-unlocked) EXPECT=enabled ;;
    --yes|-y) ASSUME_YES=1 ;;
    --help|-h) usage; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

# ---------------------------------------------------------------- output + log (everything sanitized)
umask 077
mkdir -p "$DATA_HOME"; chmod 700 "$DATA_HOME" 2>/dev/null || true
: >"$LOG"; chmod 600 "$LOG" 2>/dev/null || true

# shellcheck disable=SC2059
emit() { local s; s="$(printf "$@" | sanitize)"; printf '%s\n' "$s"; printf '%s\n' "$s" >>"$LOG"; }
logonly() { printf '%s\n' "$*" | sanitize >>"$LOG"; }
section() { emit ''; emit '%s' '----------------------------------------'; emit '%s' "$*"; emit '%s' '----------------------------------------'; }

RES_S=(); RES_N=(); RES_D=()
record() { RES_S+=("$1"); RES_N+=("$2"); RES_D+=("${3:-}"); emit '%-4s %s%s' "$1" "$2" "${3:+  $3}"; }
fail_count() { local i n=0; for i in "${!RES_S[@]}"; do if [ "${RES_S[$i]}" = FAIL ]; then n=$((n+1)); fi; done; echo "$n"; }

cleanup() {
  local rc=$? d w
  if [ -n "$WORK" ] && [ -d "$WORK" ]; then
    for d in "$VPS_DIR" "$WWW_DIR"; do
      if [ -d "$d/.git" ]; then
        git -C "$d" worktree list --porcelain 2>/dev/null | sed -n 's#^worktree ##p' | grep -F "$WORK/" | while read -r w; do git -C "$d" worktree remove --force "$w" >/dev/null 2>&1 || true; done
        git -C "$d" worktree prune >/dev/null 2>&1 || true
      fi
    done
    rm -rf "$WORK"
  fi
  exit "$rc"
}
trap cleanup EXIT

# ---------------------------------------------------------------- prerequisites
is_termux() { if [ -n "${TERMUX_VERSION:-}" ] || [ -d "${PREFIX:-/nonexistent}/bin" ]; then command -v pkg >/dev/null 2>&1; else return 1; fi; }

# Reads a line from the terminal (or stdin when there is no terminal). Prompt goes to stderr.
read_answer() {
  local a=""
  printf '%s' "$1" >&2
  if { : </dev/tty; } 2>/dev/null; then read -r a </dev/tty || a=""; else read -r a || a=""; fi
  printf '%s' "$a"
}

ask_yes() {
  if [ "$ASSUME_YES" = 1 ]; then return 0; fi
  case "$(read_answer "$1 [y/N] ")" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

check_prereqs() {
  section "0. Tools"
  local pair cmd pk missing=0
  for pair in git:git node:nodejs python3:python curl:curl; do
    cmd="${pair%%:*}"; pk="${pair##*:}"
    if command -v "$cmd" >/dev/null 2>&1; then continue; fi
    if is_termux && ask_yes "Missing '$cmd'. Install with: pkg install -y $pk ?"; then pkg install -y "$pk" >/dev/null 2>&1 || true; fi
    if ! command -v "$cmd" >/dev/null 2>&1; then emit 'MISSING required tool: %s (Termux: pkg install %s)' "$cmd" "$pk"; missing=1; fi
  done
  if [ "$missing" != 0 ]; then record FAIL tools "missing required tool"; return 1; fi
  if ! command -v gh >/dev/null 2>&1 && is_termux && ask_yes "Optional: install GitHub CLI (pkg install -y gh) for exact PR lists?"; then
    pkg install -y gh >/dev/null 2>&1 || true
  fi
  local nv; nv="$(node -p 'process.versions.node' 2>/dev/null || echo 0)"
  if [ "${nv%%.*}" -lt 22 ] 2>/dev/null; then record FAIL tools "node $nv < 22"; return 1; fi
  HAVE_SQLITE=0
  if node -e "require('node:sqlite')" >/dev/null 2>&1; then HAVE_SQLITE=1; fi
  local gh_state=n; if command -v gh >/dev/null 2>&1; then gh_state=y; fi
  record PASS tools "node $nv, python $(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])'), sqlite=$HAVE_SQLITE, gh=$gh_state"
}

# ---------------------------------------------------------------- per-repo definitions
rname() { case "$1" in vps) echo VPS ;; www) echo www.aifreedomtrust.com ;; esac; }
rdir()  { case "$1" in vps) echo "$VPS_DIR" ;; www) echo "$WWW_DIR" ;; esac; }
rurl()  { case "$1" in vps) echo "$VPS_URL" ;; www) echo "$WWW_URL" ;; esac; }
rsparse() { case "$1" in vps) echo "ops/mail cloudflare tests scripts docs .github" ;; www) echo ".github/federation-mcp-candidate" ;; esac; }
rmerge() { case "$1" in vps) echo "$VPS_MERGE" ;; www) echo "$WWW_MERGE" ;; esac; }
rextra() { case "$1" in vps) echo "$VPS_EXTRA" ;; www) echo "$WWW_EXTRA" ;; esac; }

# shellcheck disable=SC2034  # read through a nameref in verify_refs
PR_BRANCHES_vps=(); PR_BRANCHES_www=()

gh_ready() { command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; }

# Prints the same-repo open PR head branches, one per line, and records the source in $WORK/prsrc.<key>.
# gh when authenticated, else the public GitHub API, else every remote branch.
list_pr_branches() { # key
  local key="$1" name dir; name="$(rname "$key")"; dir="$(rdir "$key")"
  if gh_ready; then
    local out
    if out="$(gh pr list -R "$ORG/$name" --state open --limit 200 --json headRefName,isCrossRepository 2>/dev/null)"; then
      if printf '%s' "$out" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{for(const p of JSON.parse(s||"[]"))if(!p.isCrossRepository)console.log(p.headRefName)})'; then
        echo gh >"$WORK/prsrc.$key"; return 0
      fi
    fi
  fi
  local page=1 body names="" ok=1 count
  while :; do
    body="$(curl -fsS -m 30 -H 'Accept: application/vnd.github+json' "$API_BASE/repos/$ORG/$name/pulls?state=open&per_page=100&page=$page" 2>/dev/null)" || { ok=0; break; }
    count="$(printf '%s' "$body" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{const a=JSON.parse(s);if(!Array.isArray(a))process.exit(3);for(const p of a)if(p.head&&p.head.repo&&p.base&&p.head.repo.full_name===p.base.repo.full_name)console.log(p.head.ref);console.error("COUNT "+a.length)})' 2>"$WORK/cnt.$key")" || { ok=0; break; }
    names="$names$count"$'\n'
    if [ "$(sed 's/COUNT //' "$WORK/cnt.$key")" -lt 100 ]; then break; fi
    page=$((page+1))
  done
  if [ "$ok" = 1 ]; then echo api >"$WORK/prsrc.$key"; printf '%s' "$names"; return 0; fi
  echo "all remote branches" >"$WORK/prsrc.$key"
  git -C "$dir" for-each-ref --format='%(refname:strip=3)' refs/remotes/origin | grep -vE '^(HEAD|main|gh-pages)$' || true
}

sync_repo() { # key
  local key="$1" name dir url; name="$(rname "$key")"; dir="$(rdir "$key")"; url="$(rurl "$key")"
  emit ''; emit '%s' "== $name"
  if [ ! -d "$dir/.git" ]; then
    mkdir -p "$(dirname "$dir")"
    emit 'cloning into %s' "$dir"
    local rc=0
    if [ "$url" = "$GITHUB_BASE/$ORG/$name.git" ] && gh_ready; then gh repo clone "$ORG/$name" "$dir" >>"$LOG" 2>&1 || rc=$?
    else git clone "$url" "$dir" >>"$LOG" 2>&1 || rc=$?; fi
    if [ "$rc" != 0 ]; then record FAIL "sync $key" "clone failed (see log)"; return 1; fi
  fi
  if ! git -C "$dir" remote get-url origin >/dev/null 2>&1; then record FAIL "sync $key" "no origin remote"; return 1; fi

  local dirty; dirty="$(git -C "$dir" status --porcelain --untracked-files=no | wc -l | tr -d ' ')"
  if [ "$dirty" != 0 ]; then
    if [ "$STASH" = 1 ]; then
      git -C "$dir" stash push --include-untracked -m "aift-verify-and-sync $TS_NOW" >>"$LOG" 2>&1 || { record FAIL "sync $key" "stash failed"; return 1; }
      emit 'stashed %s change(s); restore with: git -C %s stash pop' "$dirty" "$dir"
    else
      emit 'STOPPED: %s has %s uncommitted change(s). Nothing was touched.' "$name" "$dirty"
      emit 'Save them (git -C %s stash push -u) or rerun with --stash.' "$dir"
      record FAIL "sync $key" "uncommitted changes ($dirty)"; return 1
    fi
  fi

  git -C "$dir" fetch --all --prune >>"$LOG" 2>&1 || { record FAIL "sync $key" "fetch failed (network/auth?)"; return 1; }
  if ! git -C "$dir" rev-parse --verify -q refs/remotes/origin/main >/dev/null; then record FAIL "sync $key" "origin/main missing"; return 1; fi

  local cur created=0 updated=0 current=0 ahead=0 div=0 notes="" br list l r
  cur="$(git -C "$dir" symbolic-ref -q --short HEAD || echo '')"
  list="$(list_pr_branches "$key")" || list=""
  local prs=()
  mapfile -t prs < <(printf '%s\n' "$list" | sed '/^$/d')
  # shellcheck disable=SC2034
  if [ "$key" = vps ]; then PR_BRANCHES_vps=("${prs[@]+"${prs[@]}"}"); else PR_BRANCHES_www=("${prs[@]+"${prs[@]}"}"); fi
  emit 'open PR branches: %s (via %s)' "${#prs[@]}" "$(cat "$WORK/prsrc.$key" 2>/dev/null || echo '?')"
  for br in main "${prs[@]+"${prs[@]}"}"; do
    if ! git check-ref-format --branch "$br" >/dev/null 2>&1; then emit 'skip odd branch name'; continue; fi
    if ! git -C "$dir" rev-parse --verify -q "refs/remotes/origin/$br" >/dev/null; then emit 'skip %s (not on origin)' "$br"; continue; fi
    if ! git -C "$dir" rev-parse --verify -q "refs/heads/$br" >/dev/null; then
      if git -C "$dir" branch --track "$br" "origin/$br" >>"$LOG" 2>&1; then created=$((created+1)); fi
      continue
    fi
    l="$(git -C "$dir" rev-parse "refs/heads/$br")"; r="$(git -C "$dir" rev-parse "refs/remotes/origin/$br")"
    if [ "$l" = "$r" ]; then current=$((current+1)); continue; fi
    if git -C "$dir" merge-base --is-ancestor "$l" "$r"; then
      if [ "$br" = "$cur" ]; then
        if git -C "$dir" merge --ff-only "origin/$br" >>"$LOG" 2>&1; then updated=$((updated+1)); else div=$((div+1)); notes="$notes $br(ff-failed)"; fi
      else
        if git -C "$dir" fetch -q . "refs/remotes/origin/$br:refs/heads/$br" >>"$LOG" 2>&1; then updated=$((updated+1)); else div=$((div+1)); notes="$notes $br(ff-failed)"; fi
      fi
    elif git -C "$dir" merge-base --is-ancestor "$r" "$l"; then
      ahead=$((ahead+1)); notes="$notes $br(ahead)"
    else
      div=$((div+1)); notes="$notes $br(diverged)"
    fi
  done
  emit 'branches: %s new, %s fast-forwarded, %s current, %s local-ahead, %s diverged' "$created" "$updated" "$current" "$ahead" "$div"
  if [ -n "$notes" ]; then emit 'left untouched:%s' "$notes"; fi
  local ml mr; ml="$(git -C "$dir" rev-parse refs/heads/main)"; mr="$(git -C "$dir" rev-parse refs/remotes/origin/main)"
  if [ "$ml" != "$mr" ]; then record FAIL "sync $key" "local main is not origin/main (ahead/diverged); not touched"; return 1; fi
  record PASS "sync $key" "main=$(git -C "$dir" rev-parse --short=8 main), ${#prs[@]} PR branches"
}

# ---------------------------------------------------------------- worktrees + suites
# Sparse, detached, throw-away worktree: the founder's own checkout is never touched.
mkwt() { # key ref label -> prints path
  local key="$1" ref="$2" label="$3" dir path; dir="$(rdir "$key")"; path="$WORK/$label"
  git -C "$dir" worktree add --detach --no-checkout -q "$path" "$ref" >>"$LOG" 2>&1 || return 1
  # shellcheck disable=SC2046
  { git -C "$path" sparse-checkout init --cone && git -C "$path" sparse-checkout set $(rsparse "$key") && git -C "$path" read-tree -mu HEAD; } >>"$LOG" 2>&1 || return 1
  printf '%s' "$path"
}

# Suites run with a clean environment (no tokens), like CI. Termux needs LD_PRELOAD (termux-exec) kept.
clean_env() { env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" LANG=C.UTF-8 ${PREFIX:+PREFIX="$PREFIX"} ${LD_PRELOAD:+LD_PRELOAD="$LD_PRELOAD"} ${TERMUX_VERSION:+TERMUX_VERSION="$TERMUX_VERSION"} AIFT_VERIFY_NESTED=1 "$@"; }

SUITE_STATUS=""; SUITE_DETAIL=""
SUITES_RUN=0; SUITES_FAIL=0; SUITE_TESTS=0
REF_RESULT=""; REF_SUMMARY=""; E2E_RESULT=""

# run_suite kind label workdir cmd  -> sets SUITE_STATUS / SUITE_DETAIL; appends sanitized output to the log
run_suite() {
  local kind="$1" label="$2" wd="$3" cmd="$4" out rc=0 tmo=()
  out="$WORK/out.$RANDOM"
  if command -v timeout >/dev/null 2>&1; then tmo=(timeout "$SUITE_TIMEOUT"); fi
  ( cd "$wd" && clean_env "${tmo[@]+"${tmo[@]}"}" bash -c "$cmd" ) >"$out" 2>&1 || rc=$?
  { printf '\n### %s (exit %s)\n' "$label" "$rc"; cat "$out"; } | sanitize >>"$LOG"
  local t=0 p=0 f=0 s=0
  case "$kind" in
    node)
      t="$(sed -nE 's/^ℹ tests ([0-9]+).*/\1/p' "$out" | tail -1)"; p="$(sed -nE 's/^ℹ pass ([0-9]+).*/\1/p' "$out" | tail -1)"
      f="$(sed -nE 's/^ℹ fail ([0-9]+).*/\1/p' "$out" | tail -1)"; s="$(sed -nE 's/^ℹ skipped ([0-9]+).*/\1/p' "$out" | tail -1)"
      t="${t:-0}"; p="${p:-0}"; f="${f:-0}"; s="${s:-0}"
      if [ "$rc" = 0 ] && [ "$f" = 0 ] && [ "$p" -gt 0 ]; then SUITE_STATUS=PASS; else SUITE_STATUS=FAIL; fi
      SUITE_DETAIL="$p/$t"; if [ "$s" != 0 ]; then SUITE_DETAIL="$SUITE_DETAIL skip$s"; fi ;;
    py)
      t="$(sed -nE 's/^Ran ([0-9]+) tests?.*/\1/p' "$out" | tail -1)"; t="${t:-0}"
      s="$(sed -nE 's/^OK \(skipped=([0-9]+)\).*/\1/p' "$out" | tail -1)"; s="${s:-0}"
      if [ "$rc" = 0 ] && [ "$t" -gt 0 ]; then SUITE_STATUS=PASS; p=$((t - s)); else SUITE_STATUS=FAIL; p=0; fi
      SUITE_DETAIL="$p/$t"; if [ "$s" != 0 ]; then SUITE_DETAIL="$SUITE_DETAIL skip$s"; fi ;;
    e2e)
      local line; line="$(sed -nE 's/.*PASS \(([0-9]+)\/([0-9]+)\).*/\1 \2/p' "$out" | tail -1)"
      if [ "$rc" = 0 ] && [ -n "$line" ] && [ "${line% *}" = "${line#* }" ]; then SUITE_STATUS=PASS; SUITE_DETAIL="${line% *}/${line#* }"; else SUITE_STATUS=FAIL; SUITE_DETAIL="exit $rc"; fi ;;
  esac
  if [ "$SUITE_STATUS" = FAIL ]; then
    emit '  ---- last lines of %s ----' "$label"
    tail -n 12 "$out" | sanitize | sed 's/^/  | /' | tee -a "$LOG"
  fi
  rm -f "$out"
}

# Runs every applicable suite in worktree $2 for repo key $1. Sets REF_RESULT (PASS/FAIL/NONE) and REF_SUMMARY.
run_ref_suites() { # key wt label
  local key="$1" wt="$2" label="$3" ran=0 bad=0
  _one() { # kind name dir cmd [needs_sqlite]
    local kind="$1" nm="$2" d="$3" c="$4" need="${5:-0}" n
    if [ "$need" = 1 ] && [ "$HAVE_SQLITE" != 1 ]; then emit '  FAIL %s needs node:sqlite (node >= 22.13)' "$nm"; ran=$((ran+1)); bad=$((bad+1)); return 0; fi
    run_suite "$kind" "$label/$nm" "$d" "$c"
    emit '  %-4s %-10s %s' "$SUITE_STATUS" "$nm" "$SUITE_DETAIL"
    ran=$((ran+1)); if [ "$SUITE_STATUS" != PASS ]; then bad=$((bad+1)); fi
    n="${SUITE_DETAIL%%/*}"; case "$n" in ''|*[!0-9]*) ;; *) SUITE_TESTS=$((SUITE_TESTS + n)) ;; esac
    return 0
  }
  case "$key" in
    vps)
      if [ -f "$wt/tests/test-mail-termux.py" ]; then _one py termux-py "$wt" "python3 tests/test-mail-termux.py"; fi
      if [ -f "$wt/tests/test-mail-compose.py" ]; then _one py compose-py "$wt" "python3 tests/test-mail-compose.py"; fi
      if compgen -G "$wt/ops/mail/termux/test/*.test.mjs" >/dev/null; then _one node preflight "$wt" "node --test ops/mail/termux/test/*.test.mjs"; fi
      if compgen -G "$wt/ops/mail/relay/test/*.test.mjs" >/dev/null; then _one node relay "$wt/ops/mail/relay" "node --test test/*.test.mjs"; fi
      if compgen -G "$wt/cloudflare/mail-worker/test/*.test.mjs" >/dev/null; then _one node worker "$wt/cloudflare/mail-worker" "node --test test/*.test.mjs" 1; fi
      if [ -f "$wt/tests/test-verify-and-sync.py" ] && [ -z "${AIFT_VERIFY_NESTED:-}" ]; then _one py verify-py "$wt" "python3 tests/test-verify-and-sync.py"; fi
      ;;
    www)
      if compgen -G "$wt/.github/federation-mcp-candidate/tests/*.test.mjs" >/dev/null; then _one node gateway "$wt/.github/federation-mcp-candidate" "node --test tests/*.test.mjs"; fi
      ;;
  esac
  SUITES_RUN=$((SUITES_RUN + ran)); SUITES_FAIL=$((SUITES_FAIL + bad))
  if [ "$ran" = 0 ]; then REF_RESULT=NONE; REF_SUMMARY="no mail suites on this ref"
  elif [ "$bad" = 0 ]; then REF_RESULT=PASS; REF_SUMMARY="$ran suites ok"
  else REF_RESULT=FAIL; REF_SUMMARY="$bad of $ran failed"; fi
}

run_e2e() { # vps_wt www_wt label
  local v="$1" w="$2" label="$3"
  if [ ! -f "$v/cloudflare/mail-worker/e2e/gateway-signup.e2e.mjs" ] || [ ! -f "$w/.github/federation-mcp-candidate/src/email-destinations.mjs" ]; then
    record SKIP "e2e $label" "pair lacks relay e2e or gateway code"; E2E_RESULT=NONE; return 0
  fi
  if [ "$HAVE_SQLITE" != 1 ]; then record FAIL "e2e $label" "needs node:sqlite"; E2E_RESULT=FAIL; return 0; fi
  run_suite e2e "e2e/$label" "$v" "GATEWAY_DIR='$w/.github/federation-mcp-candidate' node cloudflare/mail-worker/e2e/gateway-signup.e2e.mjs"
  record "$SUITE_STATUS" "e2e $label" "$SUITE_DETAIL"; E2E_RESULT="$SUITE_STATUS"
  case "$SUITE_DETAIL" in */*) SUITE_TESTS=$((SUITE_TESTS + ${SUITE_DETAIL%%/*})) ;; esac
}

declare -A WT_PATHS=()
verify_refs() {
  section "2. Verify (tests in clean worktrees)"
  local key br dir lbl wt seen
  for key in vps www; do
    dir="$(rdir "$key")"
    git -C "$dir" worktree prune >/dev/null 2>&1 || true
    local branches=(main); seen=" main "
    local -n prlist="PR_BRANCHES_$key"
    local want=""
    want="$(rmerge "$key") $(rextra "$key")"
    if [ "$ALL_PRS" = 1 ]; then want="$want ${prlist[*]-}"; fi
    for br in $want; do
      case "$seen" in *" $br "*) continue ;; esac
      seen="$seen$br "; branches+=("$br")
    done
    for br in "${branches[@]}"; do
      emit ''; emit '%s' "$(rname "$key")@$br"
      if ! git -C "$dir" rev-parse --verify -q "refs/remotes/origin/$br" >/dev/null; then
        record FAIL "$key@$br" "branch not on origin (closed/merged/renamed?)"; continue
      fi
      lbl="$key-$RANDOM"
      if ! wt="$(mkwt "$key" "origin/$br" "$lbl")"; then record FAIL "$key@$br" "worktree failed (see log)"; continue; fi
      WT_PATHS["$key:$br"]="$wt"
      run_ref_suites "$key" "$wt" "$key@$br"
      case "$REF_RESULT" in
        PASS) record PASS "$key@$br" "$REF_SUMMARY $(git -C "$dir" rev-parse --short=8 "origin/$br")" ;;
        NONE) record SKIP "$key@$br" "$REF_SUMMARY" ;;
        *) record FAIL "$key@$br" "$REF_SUMMARY" ;;
      esac
    done
  done
  emit ''; emit '%s' "cross-repo e2e: vps@$VPS_MAIL_BRANCH + www@$WWW_MAIL_BRANCH"
  if [ -n "${WT_PATHS[vps:$VPS_MAIL_BRANCH]:-}" ] && [ -n "${WT_PATHS[www:$WWW_MAIL_BRANCH]:-}" ]; then
    run_e2e "${WT_PATHS[vps:$VPS_MAIL_BRANCH]}" "${WT_PATHS[www:$WWW_MAIL_BRANCH]}" "gateway-relay"
  else
    record FAIL "e2e gateway-relay" "mail branches not both available"
  fi
}

# ---------------------------------------------------------------- live read-only checks
read -r -d '' LIVE_JS <<'JSEOF' || true
const E = process.env;
const DOH = E.V_DOH, DOH2 = E.V_DOH2 || '', WORKER = E.V_WORKER, DOM = E.V_DOMAIN, EXPECT = E.V_EXPECT || 'disabled';
const out = (s, n, d = '') => console.log(s + '|' + n + '|' + d);
const norm = (x) => x.toLowerCase().replace(/\.$/, '');
async function q(base, name, type) {
  const u = new URL(base); u.searchParams.set('name', name); u.searchParams.set('type', type);
  const r = await fetch(u, { headers: { accept: 'application/dns-json' }, signal: AbortSignal.timeout(15000) });
  if (!r.ok) throw new Error('http ' + r.status);
  const j = await r.json();
  const code = { MX: 15, TXT: 16 }[type];
  const ans = (j.Answer || []).filter((a) => a.type === code);
  return ans.map((a) => type === 'TXT' ? [...a.data.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((m) => m[1]).join('') : a.data);
}
async function chk(name, fn) {
  try { const [ok, d] = await fn(); out(ok ? 'PASS' : 'FAIL', name, d); }
  catch (e) { out('FAIL', name, 'could not check: ' + String(e.message || e).slice(0, 60)); }
}
const mxSet = (a) => a.map((x) => norm(x.split(/\s+/)[1] || '')).sort();
const WANT_MX = ['route1.mx.cloudflare.net', 'route2.mx.cloudflare.net', 'route3.mx.cloudflare.net'];
const MXOK = (a) => JSON.stringify(mxSet(a)) === JSON.stringify(WANT_MX);
const SPFINC = 'include:_spf.mx.cloudflare.net';
const pol = (t) => (t.match(/(?:^|;)\s*p=(\w+)/i) || [])[1] || '?';
await chk('dns apex MX x3', async () => { const a = await q(DOH, DOM, 'MX'); return [MXOK(a), a.length + ' records']; });
await chk('dns SPF (one record)', async () => { const a = (await q(DOH, DOM, 'TXT')).filter((t) => /^v=spf1\b/i.test(t)); return [a.length === 1 && a[0].includes(SPFINC), a.length + ' spf record(s)']; });
await chk('dns DKIM cf2024-1', async () => { const a = await q(DOH, 'cf2024-1._domainkey.' + DOM, 'TXT'); return [a.length === 1 && /^v=DKIM1;/.test(a[0]) && /p=[A-Za-z0-9+/=]{100,}/.test(a[0]), a.length ? 'key published' : 'absent']; });
await chk('dns DMARC apex p=none', async () => { const a = (await q(DOH, '_dmarc.' + DOM, 'TXT')).filter((t) => /^v=DMARC1/i.test(t)); return [a.length === 1 && pol(a[0]) === 'none', a.length === 1 ? 'p=' + pol(a[0]) : a.length + ' records']; });
await chk('dns DMARC mail. p=none', async () => { const a = (await q(DOH, '_dmarc.mail.' + DOM, 'TXT')).filter((t) => /^v=DMARC1/i.test(t)); return [a.length === 1 && pol(a[0]) === 'none', a.length === 1 ? 'p=' + pol(a[0]) : a.length + ' records']; });
await chk('dns cf-bounce.mail MX x3', async () => { const a = await q(DOH, 'cf-bounce.mail.' + DOM, 'MX'); return [MXOK(a), a.length + ' records']; });
await chk('dns cf-bounce.mail SPF', async () => { const a = (await q(DOH, 'cf-bounce.mail.' + DOM, 'TXT')).filter((t) => /^v=spf1\b/i.test(t)); return [a.length === 1 && a[0].includes(SPFINC), a.length + ' spf record(s)']; });
await chk('dns cf-bounce DKIM', async () => { const a = await q(DOH, 'cf-bounce._domainkey.mail.' + DOM, 'TXT'); return [a.length === 1 && /^v=DKIM1;/.test(a[0]), a.length ? 'key published' : 'absent']; });
if (DOH2) await chk('dns 2nd resolver MX', async () => { const a = await q(DOH2, DOM, 'MX'); return [MXOK(a), a.length + ' records']; });
const body = async (r) => { try { return await r.json(); } catch { return {}; } };
await chk('worker /healthz', async () => {
  const r = await fetch(WORKER + '/healthz', { signal: AbortSignal.timeout(15000) }); const j = await body(r);
  return [r.status === 200 && j.status === (EXPECT === 'disabled' ? 'disabled' : 'ok'), r.status + ' ' + (j.status || '?')];
});
await chk('worker rejects unsigned send', async () => {
  const r = await fetch(WORKER + '/v1/send', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}', signal: AbortSignal.timeout(15000) }); const j = await body(r);
  const want = EXPECT === 'disabled' ? 503 : 401;
  return [r.status === want, r.status + ' ' + (j.error || '?') + ' (want ' + want + ')'];
});
await chk('worker unknown path 404', async () => { const r = await fetch(WORKER + '/nope', { signal: AbortSignal.timeout(15000) }); return [r.status === 404, String(r.status)]; });
JSEOF

live_checks() {
  section "3. Live read-only (Cloudflare)"
  local out line s n d exp="$EXPECT" v
  if [ "$exp" = auto ]; then
    v="$(git -C "$VPS_DIR" show "origin/$VPS_MAIL_BRANCH:cloudflare/mail-worker/wrangler.jsonc" 2>/dev/null | sed -nE 's/^[[:space:]]*"MAIL_RELAY_DISABLED":[[:space:]]*"([01])".*/\1/p' | head -1)"
    case "$v" in
      1) exp=disabled ;;
      0) exp=enabled ;;
      *) record FAIL "relay expectation" "cannot read MAIL_RELAY_DISABLED (use --expect-locked/--expect-unlocked)"; return 0 ;;
    esac
    emit 'expected relay state: %s (MAIL_RELAY_DISABLED=%s in origin/%s)' "$exp" "$v" "$VPS_MAIL_BRANCH"
  else
    emit 'expected relay state: %s (flag)' "$exp"
  fi
  out="$(V_DOH="$DOH_URL" V_DOH2="$DOH2_URL" V_WORKER="$WORKER_URL" V_DOMAIN="$MAIL_DOMAIN" V_EXPECT="$exp" node --input-type=module -e "$LIVE_JS" 2>&1)" || true
  if [ -z "$out" ]; then record FAIL live "no output from live checker"; return 0; fi
  while IFS= read -r line; do
    case "$line" in
      PASS\|*|FAIL\|*) s="${line%%|*}"; line="${line#*|}"; n="${line%%|*}"; d="${line#*|}"; record "$s" "$n" "$d" ;;
      *) logonly "live: $line"; emit 'live checker said: %s' "$line" ;;
    esac
  done <<<"$out"
}

# ---------------------------------------------------------------- merge rehearsal + merge
MERGE_BLOCK=0
declare -A NEW_SHA=() MERGED_LIST=() MERGED_WT=()

rehearse_repo() { # key
  local key="$1" dir br wt base gname gmail merged="" conflicts=""
  dir="$(rdir "$key")"
  local cands=(); for br in $(rmerge "$key"); do cands+=("$br"); done
  if [ "${#cands[@]}" = 0 ]; then return 0; fi
  emit ''; emit '%s' "$(rname "$key"): rehearsal on origin/main"
  base="$(git -C "$dir" rev-parse origin/main)"
  if ! wt="$(mkwt "$key" "$base" "merge-$key")"; then record FAIL "merge $key" "worktree failed"; MERGE_BLOCK=1; return 0; fi
  gname="$(git -C "$dir" config user.name || true)"; gmail="$(git -C "$dir" config user.email || true)"
  local id=(); if [ -z "$gname" ] || [ -z "$gmail" ]; then id=(-c user.name="AIFT verify-and-sync" -c user.email="noreply@users.noreply.github.com"); fi
  for br in "${cands[@]}"; do
    if ! git -C "$dir" rev-parse --verify -q "refs/remotes/origin/$br" >/dev/null; then emit '  %s: not on origin' "$br"; conflicts="$conflicts $br(missing)"; continue; fi
    if git -C "$wt" merge-base --is-ancestor "origin/$br" HEAD 2>/dev/null; then emit '  %s: already in main' "$br"; continue; fi
    if git -C "$wt" "${id[@]+"${id[@]}"}" merge --no-edit "origin/$br" >>"$LOG" 2>&1; then
      emit '  %s: merges cleanly' "$br"; merged="$merged $br"
    else
      git -C "$wt" merge --abort >>"$LOG" 2>&1 || true
      emit '  %s: CONFLICT (merge aborted)' "$br"; conflicts="$conflicts $br"
    fi
  done
  MERGED_LIST[$key]="${merged# }"
  if [ -n "$conflicts" ]; then record FAIL "merge $key" "conflict/missing:$conflicts"; MERGE_BLOCK=1; fi
  if [ -z "$merged" ]; then
    if [ -z "$conflicts" ]; then record PASS "merge $key" "nothing to merge (already in main)"; fi
    return 0
  fi
  NEW_SHA[$key]="$(git -C "$wt" rev-parse HEAD)"
  MERGED_WT[$key]="$wt"
  run_ref_suites "$key" "$wt" "$key@merged-main"
  case "$REF_RESULT" in
    PASS) record PASS "merge $key" "main +${merged} -> $REF_SUMMARY" ;;
    NONE) record FAIL "merge $key" "no suites ran on merged tree"; MERGE_BLOCK=1 ;;
    *) record FAIL "merge $key" "suites fail on merged tree"; MERGE_BLOCK=1 ;;
  esac
}

merge_phase() {
  section "4. Merge into main"
  local key anything=0
  if [ "$(fail_count)" != 0 ]; then
    emit 'Rehearsal skipped: %s check(s) FAILED above.' "$(fail_count)"
    if [ "$MODE" = merge ]; then emit 'MERGE REFUSED: everything must PASS first.'; fi
    return 1
  fi
  for key in vps www; do rehearse_repo "$key"; done
  if [ -n "${MERGED_WT[vps]:-}" ] && [ -n "${MERGED_WT[www]:-}" ]; then
    emit ''; emit 'e2e on the merged result'
    run_e2e "${MERGED_WT[vps]}" "${MERGED_WT[www]}" "merged"
    if [ "$E2E_RESULT" = FAIL ]; then MERGE_BLOCK=1; fi
  fi
  for key in vps www; do if [ -n "${MERGED_LIST[$key]:-}" ]; then anything=1; fi; done
  if [ "$(fail_count)" != 0 ] || [ "$MERGE_BLOCK" = 1 ]; then
    emit 'Merge rehearsal FAILED. Nothing was changed.'
    if [ "$MODE" = merge ]; then emit 'MERGE REFUSED.'; fi
    return 1
  fi
  if [ "$anything" = 0 ]; then emit 'Nothing to merge: every candidate is already in main.'; return 0; fi

  emit ''; emit 'WOULD MERGE INTO main (verified, rehearsed):'
  for key in vps www; do
    if [ -n "${MERGED_LIST[$key]:-}" ]; then emit ' %s: %s' "$(rname "$key")" "${MERGED_LIST[$key]}"; fi
  done
  if [ "$MODE" != merge ]; then
    emit ''; emit 'DRY RUN: nothing merged, nothing pushed.'; emit 'To merge: rerun with --merge'
    return 0
  fi
  if [ "$SKIP_LIVE" = 1 ]; then emit 'MERGE REFUSED: live checks were skipped (--skip-live).'; return 1; fi
  if [ "$SKIP_SYNC" = 1 ]; then emit 'MERGE REFUSED: sync was skipped; main may be stale.'; return 1; fi
  for key in vps www; do
    if [ -n "${MERGED_LIST[$key]:-}" ] && [ "$(git -C "$(rdir "$key")" rev-parse main)" != "$(git -C "$(rdir "$key")" rev-parse origin/main)" ]; then
      emit 'MERGE REFUSED: %s local main != origin/main.' "$key"; return 1
    fi
  done
  emit ''
  emit 'This will, for the repos above:'
  emit ' 1. fast-forward LOCAL main to the rehearsed result'
  emit ' 2. git push origin main (no force)'
  emit 'PUSHING TO main STARTS DEPLOY WORKFLOWS:'
  if [ -n "${MERGED_LIST[www]:-}" ]; then emit ' - www.aifreedomtrust.com: deploys the MCP gateway (aift-mcp-gateway) from main'; fi
  if [ -n "${MERGED_LIST[vps]:-}" ]; then emit ' - VPS: main workflows run (mail Worker deploy stays off unless CF_MAIL_DEPLOY=enabled)'; fi
  emit 'Sign-up email needs CF_EMAIL_DESTINATIONS_TOKEN and the gateway mail settings (docs/federation-mail-cloudflare.md 12-13); this script cannot check those.'
  emit ''
  local ans=""
  if [ -n "${AIFT_VERIFY_INPUT:-}" ]; then read -r ans <"$AIFT_VERIFY_INPUT" || ans=""
  else ans="$(read_answer 'Type MERGE to proceed (anything else cancels): ')"; fi
  if [ "$ans" != "MERGE" ]; then emit 'Cancelled. Nothing was merged or pushed.'; return 1; fi
  logonly "typed MERGE"
  local rc=0 cur sha dir
  for key in vps www; do
    if [ -z "${MERGED_LIST[$key]:-}" ]; then continue; fi
    dir="$(rdir "$key")"; sha="${NEW_SHA[$key]}"
    cur="$(git -C "$dir" symbolic-ref -q --short HEAD || echo '')"
    if [ "$cur" = main ] && [ -n "$(git -C "$dir" status --porcelain --untracked-files=no)" ]; then record FAIL "push $key" "main has local changes; not touched"; rc=1; continue; fi
    if [ "$cur" = main ]; then
      git -C "$dir" merge --ff-only "$sha" >>"$LOG" 2>&1 || { record FAIL "push $key" "could not fast-forward local main"; rc=1; continue; }
    else
      git -C "$dir" fetch -q . "$sha:refs/heads/main" >>"$LOG" 2>&1 || { record FAIL "push $key" "could not fast-forward local main"; rc=1; continue; }
    fi
    if git -C "$dir" push origin main:refs/heads/main >"$WORK/push.$key" 2>&1; then
      sanitize <"$WORK/push.$key" >>"$LOG"; record PASS "push $key" "main -> $(git -C "$dir" rev-parse --short=8 main)"
    else
      sanitize <"$WORK/push.$key" | tail -n 6 | tee -a "$LOG"
      emit 'Push rejected (branch protection or auth). Local main has the merge; origin is unchanged.'
      emit 'Undo local only: git -C %s branch -f main origin/main' "$dir"
      record FAIL "push $key" "rejected"; rc=1
    fi
  done
  return "$rc"
}

# ---------------------------------------------------------------- main
summary() {
  section "RESULT"
  local i p=0 f=0 s=0
  for i in "${!RES_S[@]}"; do
    case "${RES_S[$i]}" in PASS) p=$((p+1)) ;; FAIL) f=$((f+1)) ;; *) s=$((s+1)) ;; esac
    emit '%-4s %s' "${RES_S[$i]}" "${RES_N[$i]}"
  done
  emit ''
  emit '%s pass, %s fail, %s skipped. Test cases passed (all runs): %s' "$p" "$f" "$s" "$SUITE_TESTS"
  if [ "$f" = 0 ]; then emit 'ALL CHECKS PASSED'; else emit 'NOT ALL CHECKS PASSED (nothing merged)'; fi
  emit 'log: %s' "$LOG"
}

main() {
  local key rc=0
  emit 'AIFT verify-and-sync  mode=%s  %s' "$MODE" "$(date '+%Y-%m-%d %H:%M %Z')"
  emit 'log: %s' "$LOG"
  WORK="$DATA_HOME/verify-work-$TS_NOW-$$"; mkdir -p "$WORK"
  HAVE_SQLITE=0
  if ! check_prereqs; then summary; return 1; fi
  section "1. Sync"
  if [ "$SKIP_SYNC" = 1 ]; then record SKIP sync "--skip-sync"
  else for key in vps www; do sync_repo "$key" || true; done; fi
  for key in vps www; do
    if [ ! -d "$(rdir "$key")/.git" ]; then record FAIL "repo $key" "not cloned: $(rdir "$key")"; fi
  done
  if [ -d "$VPS_DIR/.git" ] && [ -d "$WWW_DIR/.git" ]; then verify_refs; fi
  if [ "$SKIP_LIVE" = 1 ]; then record SKIP live "--skip-live"; else live_checks; fi
  merge_phase || rc=1
  summary
  if [ "$(fail_count)" != 0 ]; then rc=1; fi
  return "$rc"
}

main
