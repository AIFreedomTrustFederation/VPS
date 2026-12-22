# AIFT Cloud Android — remote operator preview

The current activity is remote-first. It probes the fixed HTTPS VPS console and opens sign-in in the system browser only after a configured marker. It starts no Termux runtime or local foreground service. The old local launcher scripts remain separate; native service/bridge source is retained but not registered as an Android component. This candidate requires a commissioned host and physical-device test. See [V77 commissioning gates](../../docs/aift-cloud-remote-commissioning.md).

Build from the repository root using `bash scripts/aift-android-runtime-bootstrap.sh`, then `gradle assembleDebug` in this directory. A debug APK is not an authorized production release.
