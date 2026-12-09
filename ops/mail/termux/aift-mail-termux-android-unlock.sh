#!/usr/bin/env bash
# Lifts Android's background-process limit ("phantom process killer") on this phone,
# over wireless debugging from Termux itself (no computer, no root).
#
# Android 12+ can kill Termux child processes (Mox, proot, the relay) with SIGKILL:
# Termux then shows "[Process completed (signal 9) - press Enter]". Android 14+ has a
# Developer options toggle for this; Android 12 and 13 need adb. This script automates
# the adb route: it opens Developer options, finds the pairing port itself, asks only
# for the 6-digit pairing code, finds the connect port itself, applies the settings and
# reads them back.
#
# Android does not let any app read the pairing code, so the code is the one thing the
# user has to type. Everything stays on this phone (localhost, with the phone's own
# Wi-Fi address as a fallback); the code is never printed or saved.
#
# Usage:
#   bash ops/mail/termux/aift-mail-termux-android-unlock.sh            # pair/connect if needed, apply, verify
#   bash ops/mail/termux/aift-mail-termux-android-unlock.sh --status   # read-only
#   bash ops/mail/termux/aift-mail-termux-android-unlock.sh --undo     # restore Android defaults
#   bash ops/mail/termux/aift-mail-termux-android-unlock.sh PAIR_PORT CODE   # non-interactive pairing
# Env (non-interactive): AIFT_ADB_PAIR_PORT, AIFT_ADB_PAIR_CODE, AIFT_ADB_CONNECT_PORT
# Exit: 0 = PASS / done, 1 = FAIL or could not connect, 2 = usage error.
set -Eeuo pipefail

UNLOCK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$UNLOCK_DIR/lib.sh"

PHANTOM_MAX=2147483647
# Give up at a port prompt after this many empty / cancelled answers in a row.
MAX_BLANK_PROMPTS="${AIFT_UNLOCK_MAX_BLANK_PROMPTS:-5}"
ADB_TIMEOUT="${AIFT_ADB_TIMEOUT:-20}"
PAIR_POLL_SECS="${AIFT_UNLOCK_PAIR_POLL_SECS:-90}"
CONNECT_POLL_SECS="${AIFT_UNLOCK_CONNECT_POLL_SECS:-20}"
PRECHECK_POLL_SECS="${AIFT_UNLOCK_PRECHECK_POLL_SECS:-4}"
POLL_INTERVAL="${AIFT_UNLOCK_POLL_INTERVAL:-2}"
# A bare number at a port prompt is a pairing code only if it has exactly 6 digits
# and is above 65535 (so it cannot be a port). Any valid port, e.g. 36599, is a port.

MODE=apply
ARG_PORT=""
ARG_CODE=""
for a in "$@"; do
  case "$a" in
    --status) MODE=status ;;
    --undo) MODE=undo ;;
    -h | --help) MODE=help ;;
    -*) printf 'unknown option: %s\n' "$a" >&2; MODE=help ;;
    *)
      if [ -z "$ARG_PORT" ]; then ARG_PORT="$a"
      elif [ -z "$ARG_CODE" ]; then ARG_CODE="$a"
      fi
      ;;
  esac
done
PAIR_PORT="${ARG_PORT:-${AIFT_ADB_PAIR_PORT:-}}"
PAIR_CODE="${ARG_CODE:-${AIFT_ADB_PAIR_CODE:-}}"
CONNECT_PORT="${AIFT_ADB_CONNECT_PORT:-}"

usage() {
  cat <<'USAGE'
Usage: bash ops/mail/termux/aift-mail-termux-android-unlock.sh [--status | --undo] [PAIR_PORT CODE]

  (no option)  Connect adb to this phone over wireless debugging (pair if needed),
               raise the phantom-process limit, and read it back: PASS or FAIL.
  --status     Read-only: show the current values.
  --undo       Put the settings back to Android defaults.
  PAIR_PORT CODE   Pairing port and 6-digit code, for non-interactive use
               (or env AIFT_ADB_PAIR_PORT / AIFT_ADB_PAIR_CODE).
USAGE
}

valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
valid_code() { [[ "$1" =~ ^[0-9]{6}$ ]]; }

have_tty() { (exec </dev/tty) 2>/dev/null; }

# Run adb with a time limit so a stuck adb server never hangs the script.
adb_t() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "$ADB_TIMEOUT" adb "$@"
  else
    adb "$@"
  fi
}

ensure_adb() {
  if command -v adb >/dev/null 2>&1; then return 0; fi
  if command -v pkg >/dev/null 2>&1; then
    say "adb not found; installing android-tools"
    pkg install -y android-tools >/dev/null 2>&1 || true
  fi
  command -v adb >/dev/null 2>&1 || die "adb is not installed (run: pkg install -y android-tools)"
}

# Is there an adb device in state "device"?
adb_connected() {
  adb_t devices 2>/dev/null | awk 'NR > 1 && $2 == "device" { f = 1 } END { exit !f }'
}

# Port of the first mDNS service of the given type ("_adb-tls-connect._tcp" or
# "_adb-tls-pairing._tcp"). Prints only the port, never the address.
mdns_port() {
  local want="$1"
  adb_t mdns services 2>/dev/null | awk -v want="$want" '
    {
      for (i = 1; i <= NF; i++) {
        if ($i == want && i < NF) {
          addr = $(i + 1)
          sub(/^.*:/, "", addr)
          if (addr ~ /^[0-9]+$/) { print addr; exit }
        }
      }
    }'
}

# Poll mdns_port for up to $2 seconds.
poll_mdns_port() {
  local want="$1" secs="$2" waited=0 port
  while :; do
    port="$(mdns_port "$want" || true)"
    if valid_port "$port"; then printf '%s' "$port"; return 0; fi
    [ "$waited" -ge "$secs" ] && return 1
    sleep "$POLL_INTERVAL"
    waited=$((waited + POLL_INTERVAL))
  done
}

# Try to open Developer options / Wireless debugging. Best effort: if it fails the
# user opens it by hand (printed instructions).
open_settings_screen() {
  local am_bin="" cand out
  for cand in am /system/bin/am; do
    if command -v "$cand" >/dev/null 2>&1; then am_bin="$cand"; break; fi
  done
  [ -n "$am_bin" ] || return 1
  for cand in \
    "-n com.android.settings/.Settings\$WirelessDebuggingActivity" \
    "-a android.settings.APPLICATION_DEVELOPMENT_SETTINGS"; do
    # shellcheck disable=SC2086
    out="$(timeout 15 "$am_bin" start $cand 2>&1 || true)"
    if printf '%s' "$out" | grep -qiE 'error|exception|denied|does not exist'; then
      continue
    fi
    if printf '%s' "$out" | grep -q 'Starting: Intent'; then
      return 0
    fi
  done
  return 1
}

notify() {
  if command -v termux-notification >/dev/null 2>&1; then
    timeout 10 termux-notification --title "AIFT mail" \
      --content "Wireless debugging: tap 'Pair device with pairing code', then enter the 6-digit code." \
      >/dev/null 2>&1 || true
  fi
}

print_pairing_instructions() {
  cat <<'TXT'

On the phone (use split screen so Termux stays visible; leaving the pairing
dialog can change the port and code):
  1. Settings > Developer options > turn Wireless debugging ON (allow this network).
  2. Tap the "Wireless debugging" label (not the switch) to open its screen.
  3. Tap "Pair device with pairing code". Leave that dialog open.
  4. Type ONLY the 6-digit Wi-Fi pairing code when asked. The script finds the ports itself.

TXT
}

# Read a termux-dialog result (JSON, e.g. {"code":-1,"text":"..."}).
# Prints the TOP-LEVEL "text" field only (never a nested "text" inside "values").
# Returns 0 = OK with non-empty text, 2 = cancelled / dismissed (code -2) or empty
# text, 1 = not a dialog JSON result (error text, nothing).
dialog_result_text() {
  local out="$1" flat code text
  flat="$(printf '%s' "$out" | tr '\n\r\t' '   ')"
  [[ "$flat" =~ ^[[:space:]]*\{ ]] || return 1
  if command -v node >/dev/null 2>&1; then
    local parsed rc=0
    parsed="$(printf '%s' "$out" | node -e '
      let s = "";
      process.stdin.on("data", d => { s += d; });
      process.stdin.on("end", () => {
        let j;
        try { j = JSON.parse(s); } catch (e) { process.exit(1); }
        if (j === null || typeof j !== "object" || Array.isArray(j)) process.exit(1);
        const code = j.code === undefined || j.code === null ? "" : String(j.code);
        const text = j.text === undefined || j.text === null ? "" : String(j.text);
        process.stdout.write(code + "\n" + text);
      });' 2>/dev/null)" || rc=$?
    if [ "$rc" = 0 ]; then
      code="${parsed%%$'\n'*}"
      if [ "$parsed" = "$code" ]; then text=""; else text="${parsed#*$'\n'}"; fi
      text="$(trim "$text")"
      if [ "$code" = "-2" ] || [ -z "$text" ]; then return 2; fi
      printf '%s' "$text"
      return 0
    fi
  fi
  # awk fallback: walk the JSON tracking nesting depth and strings, and pick up
  # only the "code" and "text" keys of the top-level object.
  local parsed
  parsed="$(printf '%s' "$out" | awk '
    BEGIN { depth = 0; instr = 0; esc = 0; tok = ""; code = ""; text = ""; have_text = 0; lastkey = "" }
    {
      n = length($0)
      for (i = 1; i <= n; i++) {
        c = substr($0, i, 1)
        if (instr) {
          if (esc) { tok = tok c; esc = 0; continue }
          if (c == "\\") { esc = 1; continue }
          if (c == "\"") {
            instr = 0
            if (depth == 1) {
              rest = substr($0, i + 1)
              if (rest ~ /^[[:space:]]*:/) { lastkey = tok }
              else if (lastkey == "text") { text = tok; have_text = 1; lastkey = "" }
            }
            tok = ""
            continue
          }
          tok = tok c
          continue
        }
        if (c == "\"") { instr = 1; tok = ""; continue }
        if (c == "{" || c == "[") { depth++; continue }
        if (c == "}" || c == "]") { depth--; continue }
        if (depth == 1 && lastkey == "code" && c ~ /[-0-9]/) { code = code c; continue }
        if (depth == 1 && c == ",") { lastkey = "" }
      }
      if (instr) tok = tok " "
    }
    END { printf "%s\n%s", code, text }
  ')"
  code="${parsed%%$'\n'*}"
  if [ "$parsed" = "$code" ]; then text=""; else text="${parsed#*$'\n'}"; fi
  text="$(trim "$text")"
  if [ "$code" = "-2" ] || [ -z "$text" ]; then return 2; fi
  printf '%s' "$text"
  return 0

}

# Ask the user for a value. Uses a termux-dialog pop-up when termux-api works,
# otherwise /dev/tty. If the pop-up is cancelled, dismissed or comes back empty,
# falls back to the /dev/tty prompt. The value goes to stdout (outer whitespace
# trimmed, inner spaces kept so "IP:port code" survives); prompts go to stderr.
# Returns 1 (nothing printed) when no value was entered anywhere.
# $3 = yes for a digits-only keyboard (codes), no to allow "IP:port" pastes.
ask_user() {
  local title="$1" hint="$2" numeric="$3" out val="" rc=0
  if command -v termux-dialog >/dev/null 2>&1; then
    if [ "$numeric" = yes ]; then
      out="$(timeout 180 termux-dialog text -n -t "$title" -i "$hint" 2>/dev/null || true)"
    else
      out="$(timeout 180 termux-dialog text -t "$title" -i "$hint" 2>/dev/null || true)"
    fi
    rc=0
    val="$(dialog_result_text "$out")" || rc=$?
    if [ "$rc" = 0 ] && [ -n "$val" ]; then printf '%s' "$val"; return 0; fi
    if [ "$rc" = 1 ] && [ -n "$(trim "$out")" ] && ! printf '%s' "$out" | grep -qiE 'not installed|error|exception|failed'; then
      # Not JSON and not an error: some builds print the plain text.
      val="$(trim "$out")"
      if [[ "$val" != *$'\n'* ]]; then printf '%s' "$val"; return 0; fi
    fi
    # Cancelled, dismissed, empty, or the Termux:API app is not installed. Fall through.
  fi
  if have_tty; then
    printf '%s (%s): ' "$title" "$hint" >/dev/tty
    IFS= read -r val </dev/tty || val=""
    val="$(trim "$val")"
    if [ -n "$val" ]; then printf '%s' "$val"; return 0; fi
  fi
  return 1
}

trim() {
  local v="$1"
  v="${v#"${v%%[![:space:]]*}"}"
  v="${v%"${v##*[![:space:]]}"}"
  printf '%s' "$v"
}

# Can we ask the user anything (pop-up or terminal)?
can_ask() { command -v termux-dialog >/dev/null 2>&1 || have_tty; }

# Parse what the user typed at a port prompt. Accepts:
#   PORT              e.g. 41234
#   IP:PORT           pasted from the popup (also localhost:PORT)
#   IP:PORT CODE      or "CODE IP:PORT" / "PORT CODE" on one line
# Sets P_PORT, P_IP, P_CODE (only the ones present).
# Returns 0 = a port was found, 2 = it looks like the 6-digit pairing code,
#         1 = not understood.
parse_port_input() {
  local in tok
  in="$(trim "$1")"
  P_PORT="" P_IP="" P_CODE=""
  [ -n "$in" ] || return 1
  # normalise separators: commas, and spaces around ':'
  in="${in//,/ }"
  in="$(printf '%s' "$in" | sed -E 's/[[:space:]]*:[[:space:]]*/:/g')"
  for tok in $in; do
    if [[ "$tok" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}:([0-9]{1,5})$ ]]; then
      P_IP="${tok%:*}"
      P_PORT="${tok##*:}"
    elif [[ "$tok" =~ ^localhost:([0-9]{1,5})$ ]]; then
      P_PORT="${tok##*:}"
    elif [[ "$tok" =~ ^[0-9]+$ ]]; then
      if [ -z "$P_PORT" ] && valid_port "$tok"; then
        # Any valid port (1-65535, e.g. a 5-digit 36599) is a port. Only an
        # exactly-6-digit number above 65535 can be a pairing code.
        P_PORT="$tok"
      elif [[ "$tok" =~ ^[0-9]{6}$ ]] && [ -z "$P_CODE" ]; then
        P_CODE="$tok"
      else
        return 1
      fi
    else
      return 1
    fi
  done
  if [ -n "$P_PORT" ] && valid_port "$P_PORT"; then return 0; fi
  if [ -n "$P_CODE" ]; then return 2; fi
  return 1
}

# The phone's own Wi-Fi IPv4 (wlan0), used only as a fallback host for adb.
# Kept in memory; never written to the repo.
wlan_ipv4() {
  local v=""
  if command -v ip >/dev/null 2>&1; then
    v="$(ip -4 -o addr show wlan0 2>/dev/null | awk '{ for (i = 1; i <= NF; i++) if ($i == "inet") { split($(i + 1), a, "/"); print a[1]; exit } }' || true)"
  fi
  if [ -z "$v" ] && command -v ifconfig >/dev/null 2>&1; then
    v="$(ifconfig wlan0 2>/dev/null | awk '/inet (addr:)?/ { for (i = 1; i <= NF; i++) { t = $i; sub(/^addr:/, "", t); if (t ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/) { print t; exit } } }' || true)"
  fi
  printf '%s' "$v"
}

# Hosts to try, in order: localhost, the IP the user pasted, the Wi-Fi IP.
candidate_hosts() {
  local pasted="${1:-}" w seen=" localhost "
  printf 'localhost\n'
  w="$(wlan_ipv4)"
  for h in "$pasted" "$w"; do
    [ -n "$h" ] || continue
    [[ "$h" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || continue
    case "$seen" in *" $h "*) continue ;; esac
    seen="$seen$h "
    printf '%s\n' "$h"
  done
}

# Hide IPv4 addresses in adb output before showing it.
redact_ips() { sed -E 's/([0-9]{1,3}\.){3}[0-9]{1,3}/<ip>/g'; }

# adb pair HOST:PORT CODE. 0 = paired. Sets PAIR_ERR to adb's first line (code masked).
pair_host() {
  local host="$1" port="$2" code="$3" out
  out="$(adb_t pair "$host:$port" "$code" 2>&1 || true)"
  if printf '%s' "$out" | grep -qi 'successfully paired'; then PAIR_ERR=""; return 0; fi
  out="${out//"$code"/******}"
  PAIR_ERR="$(printf '%s' "$out" | redact_ips | grep -v '^[[:space:]]*$' | head -n1 || true)"
  return 1
}

# One pairing attempt: localhost first; if that fails, the pasted IP / Wi-Fi IP
# with the same port and code.
pair_with_fallbacks() {
  local port="$1" code="$2" pasted="${3:-}" h first=1
  while IFS= read -r h; do
    if pair_host "$h" "$port" "$code"; then
      if [ "$first" = 1 ]; then say "Paired (via localhost)."; else say "Paired (via the phone's Wi-Fi address)."; fi
      return 0
    fi
    printf '[AIFT mail] pairing via %s failed: %s\n' "$([ "$first" = 1 ] && echo localhost || echo 'the Wi-Fi address')" "${PAIR_ERR:-no output}" >&2
    first=0
  done < <(candidate_hosts "$pasted")
  return 1
}

# Ask for the pairing port (and maybe the code on the same line). Never exits on
# bad input: says what was wrong and asks again (up to $1 tries).
# Sets ASK_PORT, ASK_IP, ASK_CODE.
ask_pairing_endpoint() {
  local tries="${1:-5}" i rc input
  ASK_PORT="" ASK_IP="" ASK_CODE=""
  for ((i = 1; i <= tries; i++)); do
    input="$(ask_user "ADB pairing port" "paste 'IP address & Port' from the pairing dialog, e.g. IP:port" no || true)"
    input="$(trim "$input")"
    if [ -z "$input" ]; then
      if ! can_ask; then return 1; fi
      warn "no pairing port was entered (pop-up cancelled or empty). Please enter the port after the colon in the pairing dialog."
      continue
    fi
    rc=0
    parse_port_input "$input" || rc=$?
    if [ "$rc" = 0 ]; then
      ASK_PORT="$P_PORT" ASK_IP="$P_IP" ASK_CODE="$P_CODE"
      return 0
    elif [ "$rc" = 2 ]; then
      warn "that looks like the pairing code; the port is the number after the colon in 'IP address & Port'. Please enter the port."
    else
      warn "that is not a port (try the number after the colon, or paste 'IP:port')."
    fi
  done
  return 1
}

do_pair() {
  local attempt port code pasted new_port paired=0 rc
  port="" code="" pasted=""

  # First attempt only: env/args, else mDNS detection.
  port="$PAIR_PORT"
  code="$PAIR_CODE"
  if [ -n "$port" ]; then
    rc=0
    parse_port_input "$port" || rc=$?
    if [ "$rc" = 0 ]; then
      port="$P_PORT"; pasted="$P_IP"
      [ -z "$code" ] && [ -n "$P_CODE" ] && code="$P_CODE"
    elif [ "$rc" = 2 ]; then
      warn "the given pairing port looks like a 6-digit pairing code; ignoring it (the port is the number after the colon)"
      port=""
    else
      warn "the given pairing port is not valid; ignoring it"
      port=""
    fi
  fi
  if [ -z "$port" ]; then
    say "Looking for the pairing port (tap 'Pair device with pairing code' now)..."
    port="$(poll_mdns_port _adb-tls-pairing._tcp "$PAIR_POLL_SECS" || true)"
    if [ -n "$port" ]; then
      say "Found the pairing port automatically."
    else
      warn "could not detect the pairing port automatically"
      ask_pairing_endpoint 5 || die "no pairing port. Open 'Pair device with pairing code' and run this again."
      port="$ASK_PORT" pasted="$ASK_IP"
      [ -z "$code" ] && [ -n "$ASK_CODE" ] && code="$ASK_CODE"
    fi
  fi

  for attempt in 1 2 3; do
    if [ -n "$code" ] && ! valid_code "$code"; then
      warn "the given pairing code is not 6 digits; asking for it"
      code=""
    fi
    if [ -z "$code" ]; then
      code="$(ask_user "ADB pairing code" "6-digit Wi-Fi pairing code" yes || true)"
      code="${code//[[:space:]]/}"
    fi
    if ! valid_code "$code"; then
      if ! can_ask; then
        die "no pairing code given and no terminal to ask on. Pass it: AIFT_ADB_PAIR_CODE=NNNNNN (with the pairing port)"
      fi
      [ -n "$code" ] && warn "that is not a 6-digit code"
      code="$(ask_user "ADB pairing code" "6-digit Wi-Fi pairing code" yes || true)"
      code="${code//[[:space:]]/}"
      if ! valid_code "$code"; then
        if [ "$attempt" -lt 3 ]; then continue; fi
        die "no valid 6-digit pairing code. Open 'Pair device with pairing code' and re-run."
      fi
    fi

    if pair_with_fallbacks "$port" "$code" "$pasted"; then
      paired=1
      break
    fi

    # Failed: the popup's port and code change when it is reopened, so never reuse
    # them. Ask for FRESH values for the next attempt.
    code="" port="" pasted=""
    PAIR_PORT="" PAIR_CODE=""
    if [ "$attempt" -lt 3 ]; then
      say "Pairing attempt $attempt/3 failed. Tap 'Pair device with pairing code' again: the port and code change each time the dialog opens."
      new_port="$(poll_mdns_port _adb-tls-pairing._tcp "$POLL_INTERVAL" || true)"
      if [ -n "$new_port" ]; then
        port="$new_port"
      else
        ask_pairing_endpoint 5 || die "no pairing port. Open 'Pair device with pairing code' and run this again."
        port="$ASK_PORT" pasted="$ASK_IP"
        code="$ASK_CODE"
      fi
    fi
  done
  [ "$paired" = 1 ] || die "pairing failed 3 times. Open 'Pair device with pairing code' again and re-run."
}

# adb connect HOST:PORT. 0 = connected.
connect_host() {
  local host="$1" port="$2" out
  out="$(adb_t connect "$host:$port" 2>&1 || true)"
  printf '%s' "$out" | grep -qiE '^connected to|already connected' || return 1
  adb_connected
}

connect_with_fallbacks() {
  local port="$1" pasted="${2:-}" h
  while IFS= read -r h; do
    if connect_host "$h" "$port"; then return 0; fi
  done < <(candidate_hosts "$pasted")
  return 1
}

# Try the connect port from env, then the one advertised over mDNS. No prompts.
# $1 = seconds to poll mDNS (default CONNECT_POLL_SECS).
try_auto_connect() {
  local secs="${1:-$CONNECT_POLL_SECS}" port
  if adb_connected; then return 0; fi
  port="$CONNECT_PORT"
  if [ -n "$port" ]; then
    parse_port_input "$port" || true
    if [ -n "$P_PORT" ] && connect_with_fallbacks "$P_PORT" "$P_IP"; then return 0; fi
  fi
  port="$(poll_mdns_port _adb-tls-connect._tcp "$secs" || true)"
  if [ -n "$port" ] && connect_with_fallbacks "$port"; then return 0; fi
  return 1
}

# Last resort after pairing: ask for the main-screen "IP address & Port" (bare
# port or pasted IP:port). Only a real connection try with a valid port counts as
# an attempt: an empty / cancelled pop-up, a pairing code typed here, or junk
# makes the script ask again without spending an attempt.
prompt_connect() {
  local tries=0 blanks=0 bad=0 input rc
  while [ "$tries" -lt 3 ]; do
    input="$(ask_user "ADB connect port" "paste 'IP address & Port' from the Wireless debugging screen, e.g. IP:port" no || true)"
    input="$(trim "$input")"
    if [ -z "$input" ]; then
      blanks=$((blanks + 1))
      if ! can_ask || [ "$blanks" -ge "$MAX_BLANK_PROMPTS" ]; then
        warn "no connect port was entered."
        return 1
      fi
      warn "no connect port was entered (pop-up cancelled or empty). Please type the number after the colon under 'IP address & Port' on the main Wireless debugging screen."
      continue
    fi
    rc=0
    parse_port_input "$input" || rc=$?
    if [ "$rc" != 0 ]; then
      bad=$((bad + 1))
      if [ "$rc" = 2 ]; then
        warn "that looks like a pairing code; the connect port is the number after the colon under 'IP address & Port' on the main Wireless debugging screen."
      else
        warn "that is not a port (try the number after the colon, or paste 'IP:port')."
      fi
      if [ "$bad" -ge 5 ]; then return 1; fi
      continue
    fi
    tries=$((tries + 1))
    if connect_with_fallbacks "$P_PORT" "$P_IP"; then return 0; fi
    warn "could not connect with that port (attempt $tries/3)"
  done
  return 1
}

android_sdk() {
  adb_t shell getprop ro.build.version.sdk 2>/dev/null | tr -d '\r[:space:]' || true
}

read_phantom_limit() {
  local v
  v="$(adb_t shell /system/bin/device_config get activity_manager max_phantom_processes 2>/dev/null | tr -d '\r[:space:]' || true)"
  if ! [[ "$v" =~ ^[0-9]+$ ]]; then
    v="$(adb_t shell dumpsys activity settings 2>/dev/null | tr -d '\r' \
      | sed -n 's/.*max_phantom_processes=\([0-9][0-9]*\).*/\1/p' | head -n1 || true)"
  fi
  printf '%s' "$v"
}

read_sync_mode() {
  adb_t shell /system/bin/device_config get_sync_disabled_for_tests 2>/dev/null | tr -d '\r[:space:]' || true
}

read_monitor_setting() {
  adb_t shell settings get global settings_enable_monitor_phantom_procs 2>/dev/null | tr -d '\r[:space:]' || true
}

show_values() {
  local sdk limit sync mon
  sdk="$(android_sdk)"
  limit="$(read_phantom_limit)"
  sync="$(read_sync_mode)"
  mon="$(read_monitor_setting)"
  echo "android sdk:                       ${sdk:-unknown}"
  echo "max_phantom_processes:             ${limit:-unknown (Android default is 32)}"
  echo "device_config sync disabled:       ${sync:-unknown}"
  echo "settings_enable_monitor_phantom_procs: ${mon:-unset}"
}

apply_settings() {
  local sdk
  sdk="$(android_sdk)"
  say "Applying the phantom-process settings (Android sdk ${sdk:-unknown})"
  adb_t shell /system/bin/device_config set_sync_disabled_for_tests persistent >/dev/null 2>&1 || true
  adb_t shell /system/bin/device_config put activity_manager max_phantom_processes "$PHANTOM_MAX" >/dev/null 2>&1 || true
  if [[ "$sdk" =~ ^[0-9]+$ ]] && [ "$sdk" -ge 32 ]; then
    adb_t shell settings put global settings_enable_monitor_phantom_procs false >/dev/null 2>&1 || true
  fi
  if [[ "$sdk" =~ ^[0-9]+$ ]] && [ "$sdk" -ge 34 ]; then
    echo "Note: Android 14+ also has Developer options > 'Disable child process restrictions'."
    echo "      If an old adb value overrides that toggle, this script's settings are what count."
  fi
}

undo_settings() {
  adb_t shell /system/bin/device_config delete activity_manager max_phantom_processes >/dev/null 2>&1 || true
  adb_t shell /system/bin/device_config set_sync_disabled_for_tests none >/dev/null 2>&1 || true
}

finish_reminders() {
  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock >/dev/null 2>&1 || true
    echo "termux-wake-lock: on"
  fi
  cat <<'TXT'

Reminders:
  - Settings > Apps > Termux > Battery > Unrestricted.
  - Wireless debugging can be turned OFF now. These settings survive that, but a
    phone restart or a Google Play services reset can undo them: check with
      bash ops/mail/termux/aift-mail-termux-android-unlock.sh --status
TXT
}

# ---------------------------------------------------------------- main
case "$MODE" in
  help) usage; exit 2 ;;
esac

ensure_adb

if [ "$MODE" = status ]; then
  if adb_connected; then
    echo "adb: connected"
    show_values
    limit="$(read_phantom_limit)"
    if [ "$limit" = "$PHANTOM_MAX" ]; then echo "phantom limit: PASS (raised)"; else echo "phantom limit: not raised (default 32) - run android-unlock"; fi
    exit 0
  fi
  echo "adb: not connected"
  echo "phantom limit: unknown - run android-unlock"
  exit 0
fi

if adb_connected; then
  say "adb is already connected to this phone (pairing skipped)."
elif try_auto_connect "$PRECHECK_POLL_SECS"; then
  say "adb connected to this phone (port found automatically; pairing skipped)."
elif [ "$MODE" = undo ]; then
  die "adb is not connected, so nothing was changed. Run this without --undo to pair first."
else
  if open_settings_screen; then
    say "Opened Developer options / Wireless debugging on the phone."
  else
    say "Could not open Settings automatically; open it by hand:"
  fi
  print_pairing_instructions
  notify
  do_pair
  if ! try_auto_connect && ! prompt_connect; then
    die "adb is not connected. Check that Wireless debugging is ON and re-run."
  fi
  say "adb connected to this phone."
fi

if [ "$MODE" = undo ]; then
  say "Restoring Android defaults"
  undo_settings
  show_values
  limit="$(read_phantom_limit)"
  if [ "$limit" = "$PHANTOM_MAX" ]; then
    echo "UNDO: FAIL (max_phantom_processes is still $PHANTOM_MAX)"
    exit 1
  fi
  echo "UNDO: PASS (max_phantom_processes is back to the Android default)"
  exit 0
fi

apply_settings
echo
show_values
limit="$(read_phantom_limit)"
if [ "$limit" = "$PHANTOM_MAX" ]; then
  echo "PHANTOM LIMIT: PASS (max_phantom_processes = $PHANTOM_MAX)"
  finish_reminders
  exit 0
fi
echo "PHANTOM LIMIT: FAIL (max_phantom_processes = ${limit:-unknown}, wanted $PHANTOM_MAX)"
exit 1
