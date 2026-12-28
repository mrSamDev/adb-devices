# iOS simulator support

## Security: apps are not isolated from the host
A simulator app runs as the farm's macOS user. It can read that user's files and run `simctl`
against simulators no session has leased. Use only trusted worktrees, or a dedicated macOS user
or VM. **Open decision for the Integrator:** which of these the farm requires.

## Built
- `SimulatorClient` (`src/devicefarm/ios/`) satisfying `AdbClient`, `IosSimulatorProvider`,
  `IosSimulatorAdapter`, migration V4, `Framework.IOS_SIMULATOR`, and a crash rule.
- Wiring: `app.framework` picks client, adapter and providers; only that platform's tools are
  looked up; `build.gradle_image` is required for Android only.
- `clear_data` keeps its copy of the app, and names it in the error, when the reinstall fails.

- `open_uri` approves the app's scheme on the simulator first, because `openurl` otherwise
  shows an "Open in app?" prompt that `ui.tap` cannot answer. The approval stays on the
  simulator after release, and relies on an undocumented iOS preference.
- `samples/ios-simulator/`, a two-screen SwiftUI app.

## Faked
- `simctl` and AXe are scripted in every test. `tests/fixtures/ios/` are real recordings with
  identifying values replaced; AXe JSON, `Info.plist` files and the log records in the
  end-to-end test are synthetic.

## Open issues
- `log show` is run without `--info`/`--debug`, so those levels are probably absent from
  `diag.logs` (unverified).
- `input_text` passes the text as an AXe argument, so it is visible in `ps` on the host.
- Keychain items, app group containers, the pasteboard and other device-wide state survive
  release.
- A deep link may reach another app that registers the same scheme: the check only proves the
  leased app registers it, and `simctl openurl` cannot name a receiver.
- Android's typing limits apply on iOS: `%` and non-ASCII text are refused.
- Gestures and `dump_ui` start extra processes per call (scale lookup on first use,
  `launchctl list` for each inspection).
- The iOS crash rule is unverified against a real crash.
- A kept `clear_data` copy lives under the temp directory and is not cleaned up automatically.
- `ui.press_back` fails as intended, but its message tells the caller to check the phone is
  attached.
- An agent run on an iOS 18.3 simulator (AXe 2.4.1) exercised install, launch, tap, swipe,
  type, inspect and deep links. It is not a substitute for the human gate below.
- Bundle IDs with hyphens are refused (`PackageId`).

## Check output
Run with `TMPDIR=/tmp` after the review fixes:

```text
$ uv run pytest -m "not hardware" -q -p no:cacheprovider
1835 passed in 65.00s (0:01:05)
$ uv run mypy src
Success: no issues found in 103 source files
$ uv run ruff check
All checks passed!
$ uv run ruff format --check
234 files already formatted
$ uv run pre-commit run --files $(git ls-files -co --exclude-standard)
every hook Passed (check for broken symlinks: no files to check, Skipped)
```

Coverage was not measured. A `data_dir` holding a database but no `platform` marker is treated
as Android.

## Contract requests
- `docs/contract-requests/2026-12-ios-simulator-framework.md`

## Hardware status
| Acceptance item | Status |
| --- | --- |
| Install, launch, tap, swipe, type, `describe-ui` on a real app | not run |
| AXe pid matches `launchctl list` pid (foreground check) | not run |
| Log predicate matches installed apps | not run |
| `openurl` does not block on a confirmation prompt | not run |
| Log text of an Objective-C exception and a Swift `fatalError` | not run |
| Landscape, iPad, large screenshots | not run |
