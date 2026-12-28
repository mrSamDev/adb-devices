# iOS simulator support: plan

Branch: `architect/ios-simulator` (from `main`). Goal: lease and drive iOS simulators with the
same `devicefarm mcp|serve` CLI, MCP tools, leases and evidence as Android phones.
Reference: <https://github.com/miccou/simulator-mcp> (TypeScript, MIT).

## Findings

Seen on Xcode 16.2 with a throwaway iOS 18.1 simulator (since deleted), unless a source is named.

- **The reference's `tap` and `swipe` cannot work.** `simctl io <booted> tap 100 100` prints usage
  and exits 117; `io` offers only `enumerate`, `poll`, `recordVideo`, `screenshot`. Its tests mock
  `xcrun`. It has no UI tree, install, launch or logs either.
- Input and the UI tree therefore need [AXe](https://github.com/cameroncooke/AXe)
  (`brew install cameroncooke/axe/axe`). v2.4.1 is signed and notarized. Its flags and JSON were
  read from source; **the binary has not been run**. It is GPL-3.0: call it as a separate process,
  do not bundle it.
- `simctl io <udid> screenshot --type=png -` writes the PNG to stdout.
- `simctl getenv` gives `SIMULATOR_MAINSCREEN_WIDTH`/`HEIGHT` (pixels), `_SCALE`, `SIMULATOR_ARCHS`.
- `simctl terminate` exits 3 when the app is not running.
- `simctl spawn <udid> launchctl list` maps pid to `UIKitApplication:<bundle id>[...]`.
- Unfiltered `log show` produced 8.5 MB for 20 s just after boot, so reads need a predicate.

## Design

`SimulatorClient` satisfies the unchanged `AdbClient` protocol and emits adb's text forms
(`devices -l`, `getprop`, uiautomator XML, threadtime log). Discovery, scheduling, selectors,
evidence and the MCP tools then need no platform branches.

| Topic | Decision |
| --- | --- |
| Selection | `app.framework: ios-simulator` in the app's `devicefarm.yaml`. One process serves one platform, as it already serves one app. Use a separate `data_dir` per platform: discovery marks devices it does not list offline. |
| Devices | Booted iOS simulators only; booting is the equivalent of plugging in a phone. Shutdown, watchOS and tvOS are ignored. |
| Identity | UDID is serial and `DeviceId`; `api_level` is the iOS major version. Only a full UDID is accepted, never `booted` or a name, so a command cannot reach an unleased simulator. |
| Coordinates | Pixels outside, points to AXe (divide by scale). Density is `scale * 160`. |
| Selectors | `test_id` = accessibility identifier; `text` = value, else label; `desc` = label when a value hides it. |
| Font scale | Nearest Dynamic Type category. Size and density overrides are refused. |
| `clear_data` | Copy the installed `.app`, uninstall, reinstall. |
| `open_uri` | Refused unless the app registers the scheme, because `openurl` cannot name the receiving app. |
| `press_back` | Refused: iOS has no BACK key. |
| Builds | Prebuilt simulator `.app` directory only, copied out of the worktree without following symlinks and stored as `app.zip`. Xcode cannot run in the Docker sandbox, and unsandboxed `xcodebuild` on the host would break the build isolation rule. |

## State of the working tree (uncommitted)

The steps below are implemented; this plan is kept as the record of what was intended.
`docs/reports/IOS-SIMULATOR.md` has the current state, check output and open issues. Opening the
PR is still to do, and nothing has been run on a simulator.

## Remaining steps

Write each test first. The existing `ios/` code has none, so check that each new test fails when
the behaviour it covers is broken.

1. **Fix the mypy error, then test `ios/`** in `tests/unit/ios/`, using a recording runner like the
   one in `tests/unit/adb/test_client.py`.
   - Parsers: feed the output through `parse_devices_l`, `parse_identity`, `parse_ui_xml`,
     `foreground_package_of` and `THREADTIME`. Cover hostile labels, a multi-line log message that
     imitates another record, and two roots.
   - Client: exact argv per operation; `booted`, names and lowercase UDIDs refused; exit 3 versus
     other codes in `force_stop`; font scale round trip for all 12 categories; an unregistered
     scheme; reinstall order in `clear_data`.
   - Runner: missing AXe, dropped environment variables, an operation allowlist test.
   - Bundle: symlinked file and folder, device build, bad plist, size and count limits, executable
     bit after unpacking.
2. **Contract:** add `Framework.IOS_SIMULATOR = "ios-simulator"` to `contracts/states.py`. Regenerate
   `tests/fixtures/api/openapi.json`. Record it in `docs/contract-requests/`.
3. **Migration V4:** `builds.framework` has a CHECK list, so the table must be rebuilt.
   `artifacts` references it and foreign keys are on. Candidate to prove by test: within the
   migration, `PRAGMA defer_foreign_keys = ON`, copy rows to a temp table, drop and recreate
   `builds`, reinsert. Test it on a V3 database holding a build and an artifact, run
   `PRAGMA foreign_key_check`, and add a test that the CHECK list equals `Framework`. Update the
   version list in `test_migrate_is_idempotent`.
4. **Build provider** `build/ios.py`, `IosSimulatorProvider`: use `pack_bundle`, with
   `PrebuiltProvider`'s timeout and cancel handling. It needs only the three roots, so split the
   root checks out of `_prepare` and let `_confine` and `_fresh_log_path` accept them.
   `BuildStore._publish` hardcodes `app.apk`; keep the provider's suffix (`app.zip`) instead.
5. **Adapter** `adapters/ios_simulator.py`: `test_id_of` returns `resource_id`; share route filling
   with `AndroidNativeAdapter`; refuse `selectors.test_id: content-desc`.
6. **Crash rule** in `diagnostics/crashes.py`: tag `CoreFoundation`, message
   `*** Terminating app due to uncaught exception`. Mark it unverified, as the MAUI rules are.
7. **Wiring** in `farm.py`, `serve.py`, `__main__.py`: choose client, adapter and providers by
   framework. Look up `adb` only for Android, and `xcrun` plus optional `axe` only for iOS. Make
   `[build].gradle_image` optional, but still required for Android.
8. **End-to-end test** through `open_mcp` with a fake runner: list, reserve, build, install,
   launch, inspect, tap, logs, release.
9. **Docs:** README section, `docs/farm.example.toml`, an ownership entry for
   `src/devicefarm/ios/`, and a report from `docs/reports/TEMPLATE.md`.
10. Run the full checks, then `security-reviewer` and `reviewer`, then open the PR.

## Not run: needs a human with a booted simulator and AXe

- Install, launch, tap, swipe, type and `describe-ui` on a real app.
- Whether the AXe pid matches the `launchctl list` pid. The foreground check depends on it.
- Whether the log predicate path matches installed apps. It returned zero rows with none installed.
- Whether `openurl` shows an "Open in app?" prompt that blocks `ui.open_route`.
- The real log text of an Objective-C exception and of a Swift `fatalError`. The latter has no rule.
- Landscape coordinates, iPad, and screenshots over the 1 MB inline limit on large phones.

## Decisions for the Integrator

1. **AXe as a dependency** (GPL-3.0, separate process). Without it, listing, install, launch,
   screenshots and logs can work, but every input and inspect tool fails.
2. **Hyphens in bundle IDs.** `PackageId` rejects `com.x-y` and a contract test asserts that, yet
   such IDs are common on iOS. Recommended: widen it in its own contract PR. Until then these apps
   are refused with a clear message.
3. **Keychain items survive release.** `simctl` can reset only the whole simulator's keychain.
   Recommended: use simulators dedicated to the farm, then add that reset to cleanup.

Out of scope: booting simulators, `xcodebuild` builds, physical iPhones, and the reference's
appearance and status-bar tools.
