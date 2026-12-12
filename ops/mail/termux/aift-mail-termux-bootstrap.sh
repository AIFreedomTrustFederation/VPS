#!/usr/bin/env bash
# One command for the phone: update, unlock Android's background-process limit,
# install, start loopback, run the loopback test, show status.
#
#   cd ~/VPS && git pull && bash ops/mail/termux/aift-mail-termux-bootstrap.sh
#
# Steps, in order (stops at the first failure):
#   1. git pull            best-effort (a failure is a warning, not a stop)
#   2. android-unlock      skipped if `android-unlock --status` already shows the raised limit
#   3. install
#   4. start loopback
#   5. loopback-test
#   6. status
# The full output is also written to
#   ~/.aift-<node>/mail/logs/bootstrap-<timestamp>.log
# and that path is printed at the end so it can be shared. The log is scrubbed of
# IPv4 addresses (loopback 127.0.0.1 kept) and 6-digit pairing codes.
#
# Options:
#   --skip-unlock   do not run android-unlock
#   --skip-pull     do not run git pull
# Exit: 0 if every step passed (or was skipped), 1 if a step failed.
set -Eeuo pipefail

BOOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$BOOT_DIR/lib.sh"

SKIP_UNLOCK=0
SKIP_PULL=0
for a in "$@"; do
  case "$a" in
    --skip-unlock) SKIP_UNLOCK=1 ;;
    --skip-pull) SKIP_PULL=1 ;;
    -h | --help) sed -n '2,21p' "$0"; exit 0 ;;
    *) printf 'unknown option: %s\n' "$a" >&2; exit 2 ;;
  esac
done

ensure_dirs
LOG="${AIFT_BOOTSTRAP_LOG:-$AIFT_MAIL_LOG_DIR/bootstrap-$(date +%Y%m%d-%H%M%S).log}"

# Scrub IPv4 addresses and standalone 6-digit numbers (pairing codes) from the log.
scrub() {
  sed -E -e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/<ip>/g' \
         -e 's/(^|[^0-9.])([0-9]{6})([^0-9.]|$)/\1<6-digit>\3/g'
}

scrub_keep_loopback() {
  sed -E 's/127\.0\.0\.1/LOOPBACK_KEEP/g' | scrub | sed -E 's/LOOPBACK_KEEP/127.0.0.1/g'
}

# Outer pass: re-run ourselves with all output copied to a temp capture, then write
# a scrubbed copy to the log. Prompts still work: they read /dev/tty.
if [ -z "${AIFT_BOOTSTRAP_INNER:-}" ]; then
  cap="$(mktemp "${TMPDIR:-/tmp}/aift-bootstrap.XXXXXX")"
  rc=0
  AIFT_BOOTSTRAP_INNER=1 AIFT_BOOTSTRAP_LOG="$LOG" bash "$0" "$@" > >(tee "$cap") 2>&1 || rc=$?
  wait
  ( umask 077; scrub_keep_loopback <"$cap" >"$LOG" ) 2>/dev/null || cp "$cap" "$LOG"
  rm -f "$cap"
  chmod 600 "$LOG" 2>/dev/null || true
  exit "$rc"
fi

STEP_NAMES=()
STEP_RESULTS=()
record() { STEP_NAMES+=("$1"); STEP_RESULTS+=("$2"); }

summary() {
  local i
  echo
  echo "===== Bootstrap summary ====="
  for i in "${!STEP_NAMES[@]}"; do
    printf '  %-16s %s\n' "${STEP_NAMES[$i]}" "${STEP_RESULTS[$i]}"
  done
  echo "Full log: $LOG"
}

not_run_after() {
  local s started=0
  for s in "android-unlock" "install" "start loopback" "loopback-test" "status"; do
    if [ "$started" = 1 ]; then record "$s" "NOT RUN"; fi
    [ "$s" = "$1" ] && started=1
  done
}

run_step() {
  local label="$1" rc=0
  shift
  say "Step: $label"
  bash "$BOOT_DIR/$1" "${@:2}" || rc=$?
  if [ "$rc" -ne 0 ]; then
    record "$label" "FAIL (exit $rc)"
    not_run_after "$label"
    printf '\n[AIFT mail] Stopped: "%s" failed (exit %s). Fix that, then re-run the bootstrap.\n' "$label" "$rc" >&2
    return 1
  fi
  record "$label" "PASS"
  return 0
}

run_steps() {
  local rc=0

  # 1. git pull (best-effort)
  if [ "$SKIP_PULL" = 1 ]; then
    record "git pull" "SKIPPED"
  else
    say "Step 1/6: git pull"
    if git -C "$AIFT_MAIL_REPO_ROOT" pull --ff-only 2>&1; then
      record "git pull" "PASS"
    else
      warn "git pull failed (continuing with the files already here)"
      record "git pull" "WARN (failed, continued)"
    fi
  fi

  # 2. android-unlock, unless already raised
  if [ "$SKIP_UNLOCK" = 1 ]; then
    record "android-unlock" "SKIPPED"
  else
    say "Step 2/6: Android background-process limit (android-unlock)"
    if bash "$BOOT_DIR/aift-mail-termux-android-unlock.sh" --status 2>&1 | grep -q 'phantom limit: PASS (raised)'; then
      say "The limit is already raised; skipping android-unlock."
      record "android-unlock" "SKIPPED (already raised)"
    else
      rc=0
      bash "$BOOT_DIR/aift-mail-termux-android-unlock.sh" || rc=$?
      if [ "$rc" -ne 0 ]; then
        record "android-unlock" "FAIL (exit $rc)"
        not_run_after "android-unlock"
        return 1
      fi
      record "android-unlock" "PASS"
    fi
  fi

  # 3-5
  run_step "install" aift-mail-termux-install.sh || return 1
  run_step "start loopback" aift-mail-termux-start.sh loopback || return 1
  run_step "loopback-test" aift-mail-termux-loopback-test.sh || return 1

  # 6. status (informational)
  say "Step: status"
  rc=0
  bash "$BOOT_DIR/aift-mail-termux-status.sh" || rc=$?
  if [ "$rc" -ne 0 ]; then
    record "status" "FAIL (exit $rc)"
    return 1
  fi
  record "status" "PASS"
  return 0
}

overall=0
run_steps || overall=$?
summary
if [ "$overall" -eq 0 ]; then
  echo "BOOTSTRAP: PASS"
else
  echo "BOOTSTRAP: FAIL (stopped at the first failed step)"
fi
exit "$overall"
