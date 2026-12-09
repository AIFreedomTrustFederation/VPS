# ops/mail/termux: native Termux bring-up (no Docker, no root)

For the Android node `sacramento-node-001`. Full explanation, limits and the move
to a real host: [`docs/federation-mail-runbook.md`](../../../docs/federation-mail-runbook.md) sections 10 and 11.

| File | Purpose |
|---|---|
| `aift-mail-termux-install.sh` | pkg deps (curl, openssl-tool, coreutils, termux-tools, proot, Node 22+). On Android: `pkg install golang` and **build Mox v0.0.17 from source on the device** (`GOOS=android -buildmode=pie`; must be ELF DYN and report v0.0.17). Elsewhere: Mox arm64 download **verified against a pinned SHA-256** (`--from-file`; mismatch = refuse). Re-runnable: keeps secrets, replaces a bad binary. Secret files at 0600 |
| `mox-release.env` | the pin: Mox v0.0.17, go1.27.3, gobuilds.org URL, SHA-256, provenance (non-Android Linux download path) |
| `aift-mail-termux-preflight.sh` (+ `preflight.mjs`) | read-only: outbound 25, public IP, CGNAT guess, PTR; verdict `CAN DELIVER DIRECTLY` or `DEV/TEST NODE ONLY`; sends no mail |
| `aift-mail-termux-start.sh [loopback\|live]` | nohup + `termux-wake-lock` supervision of Mox and the relay; loopback by default; live is gated |
| `aift-mail-termux-stop.sh`, `-status.sh`, `-killswitch.sh` | stop, show, and the relay kill switch |
| `aift-mail-termux-loopback-test.sh` (+ `loopback-e2e.mjs`) | 14-check end-to-end proof incl. rejection paths and a no-leak scan |
| `aift-mail-termux-bootstrap.sh [--skip-pull] [--skip-unlock]` | one command: git pull (best-effort) › android-unlock (skipped if already raised) › install › start loopback › loopback-test › status; stops at first failure; PASS/FAIL summary; scrubbed log `logs/bootstrap-<timestamp>.log` |
| `aift-mail-termux-android-unlock.sh [--status\|--undo]` | raises Android's phantom-process limit over wireless debugging from Termux (adb via `android-tools`): auto-opens settings, auto-finds pairing and connect ports, asks only for the 6-digit code (pop-up or prompt), applies and reads back: PASS/FAIL |
| `mox/*.template` | Mox config templates (TAB indented): loopback config and domains, live config |
| `test/preflight.test.mjs` | preflight unit tests with mocked network results |

Ports (all `127.0.0.1`, all above 1023): relay 8787, Mox SMTP 1025, HTTP 1080, metrics 1081, test sink 8789.

Order: `install`, `preflight`, `start loopback`, `loopback-test`, then `status` / `stop`.
