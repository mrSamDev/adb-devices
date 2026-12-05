# Hardware smoke: first run against a real phone

Not a WP report. A one-off verification that the merged code path works on physical
hardware, plus the two defects it exposed. Run by the Integrator on a local machine.

## Device

Samsung SM-M325F (M32 5G), Android 13 / API 33, arm64-v8a, reached over Wireless
Debugging as `192.168.1.6:32793`. Not paired on this host; it appeared via `adb mdns
services` and `adb connect` was enough.

## What ran

Drive scripts in `/tmp` (not committed) importing the real `SubprocessAdbClient`,
`DiscoveryService`, `DeviceRegistry` and `LeaseService` against a real SQLite file. Only
`Clock` was faked, so lease expiry could be driven without sleeping.

| Step | Result |
| --- | --- |
| `parse_devices_l(devices_l())` | 1 device, 0 rejected |
| `getprop()` | 1443 lines |
| `battery_status()` | 92 %, not charging |
| `display_settings()` | 1080x2400, 450 dpi, font_scale 1.0 |
| `dump_ui()` | 87 nodes, `resource-id` present |
| `screencap()` | 191951 B PNG, opened and inspected |
| `tap()` / `press_back()` | ok |
| `reconcile()` | device recorded `available`/`healthy`, model `SM-M325F`, api 33 |
| `reserve(criteria)` | leased; second concurrent `reserve` correctly refused with `DeviceUnavailable` |
| `heartbeat()` | expiry 12:05 → 12:09 |
| `sweep_expired()` | reclaimed a lease left by a killed client |
| `install()` | `samples/android-native` debug APK installed |
| `launch()` | app started; screenshot shows its Sign in screen |
| `force_stop()` + `release()` | phone back to `available` |
| `logcat()` | 27 MB / 279k lines; whole-buffer read needed a wider limit (defect 3) |

Core loop proven end to end: discover, lease, install, launch, observe, release.

## Defects found

All three are fixed on branch `architect/readme`, commits `4a9c2c4`, `824c6d1` and
`84e224b`.

1. **WP02's sample app did not build as committed.** `:app:compileDebugKotlin` targets the
   JDK running Gradle while javac targets 17, so the build failed with "Inconsistent
   JVM-target compatibility". WP02's report claimed a working build. Fixed by pinning
   `kotlin.compilerOptions.jvmTarget` to 17.

2. **Neither background loop was started in `src/`.** `DiscoveryService.run` and
   `LeaseService.sweep_expired` were reachable only from tests. Consequences: a running
   farm listed no devices until a request reconciled, and a lease whose owner died was
   never reclaimed. Observed directly — a client killed mid-run left the phone `leased`
   with its session `active`. Fixed by starting both loops from the app lifespan.

3. **`logcat()` failed non-deterministically.** The same call succeeded or failed depending
   on how full the buffer was: measured ~33 MB against the 32 MiB stdout cap, so whether a
   burst got captured depended on rotation timing. Fixed by letting `AdbCommand` carry a
   per-command limit, raised only for logcat. Callers already bound what they keep.

## Not covered

- MAUI. No `maui-android` workload on the host; WP07 stays `blocked`.
- Multiple devices. One phone attached.
- Reinstall over an existing package, upgrade paths, and uninstall.
- A buffer large enough to exceed the new 256 MiB cap. Unlikely, but untested.

## Open issues

- The WP02 report should be corrected or annotated; it records a build that does not work
  from a clean tree.
- `docs/reports/DELIVERY-DECISION.md` says JDK 24 is present and JDK 17 is "pinned" in the
  Gradle image. This host has JDK 24 only, and the fix above no longer depends on 17.
- Cleanup after an expired lease relies on hooks registered by the MCP layer; the API-only
  app started here has none, so display overrides would survive a sweep.
