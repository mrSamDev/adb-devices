# Android Device Farm — Final Build Plan

Dec 3, 2026 · @Sijo Sam

## Summary

Build an open-source, agent-native Android device farm: a deterministic service that leases real phones to AI agents, builds and installs apps, drives the UI, and returns evidence tied to an exact build and commit. Ticket-to-Fix is the first consumer, and MAUI is the first framework, but neither is baked into the core.

- **What it is:** a FastAPI + MCP service on a Linux gateway on the same LAN as the phones. It is infrastructure, not another agent.
- **What makes it different:** multi-device leasing, framework plugins (MAUI, native, React Native, Flutter), and a before/after evidence trail built for agents. Single-device MCP servers and classic device farms (DeviceFarmer/STF) each cover part of this; confirm the gap against their current state before launch.
- **First proof point:** discover all paired phones, auto-select one, build the app from a worktree, install, open a target screen, screenshot it, release the phone, with no manual steps after pairing.
- **Before publishing:** confirm with Gadgeon that the project can be released as open source, since it is built alongside a work pipeline.

## Decisions

The original plan's boundaries stay; its scope shrinks for v1.

**Kept from the original plan**

- The farm is deterministic infrastructure; the calling agent does the reasoning.
- No `adb_shell` or arbitrary-command tool. Subprocesses run via `create_subprocess_exec`, never `shell=True`.
- Exclusive device leases with heartbeat, expiry, and release in a `finally` path.
- Immutable APKs and evidence, each tied to a build ID and commit SHA.
- AI visual judgement is stored as an assessment, separate from deterministic pass/fail.
- Human review still gates PR publishing in Ticket-to-Fix.
- Modular monolith: FastAPI, SQLite, in-process workers. No Redis, Celery or Kubernetes.

**Changed for v1**

| Area | Original plan | v1 |
| --- | --- | --- |
| Device states | 9 states | 5 states, with health as a separate field |
| Session states | 13 states | `active`, `released`, `expired` |
| Selection | 5 strategies | `automatic` (filters + scoring) and `explicit` |
| Build | MAUI built into the core | `BuildProvider` plugins; core accepts any APK |
| Agent access | MCP at milestone M9 | MCP from WP08 (Phase 2), used through Claude Code |
| Config | `.agent-profile.yaml` | `devicefarm.yaml` in the app repo; Ticket-to-Fix maps to it |
| Core naming | `ticket_key` | generic `run_ref` + `labels` |
| Module layout | \~60 files up front | \~6 modules, split when they hurt |

## Architecture

&#91;embedded content: architecture · core, plugins, phones\]

Callers never touch ADB directly. The core owns devices, leases, jobs and evidence; supporting a new framework means adding a BuildProvider, an AppAdapter and, only if needed, an Inspector. Control plane and device workers start in one process but talk through interfaces, so they can split onto separate hosts later.

## Framework support

Every framework ships an APK of native Android views, so device control is shared; only build, selectors, navigation and diagnostics differ. MAUI ships first, with a native Kotlin sample app as the second implementation that keeps the interfaces honest.

| Concern | Native (Kotlin/Java) | React Native | MAUI | Flutter |
| --- | --- | --- | --- | --- |
| Build | `./gradlew assembleDebug` | `npm ci` + Gradle, JS bundled in the APK | `dotnet build -f net*-android` | `flutter build apk` |
| Test ID surfaces as | `resource-id` | `testID` → `resource-id`; `accessibilityLabel` → `content-desc` | `AutomationId` → `content-desc` or `resource-id` (version-dependent) | Semantics labels, only with semantics enabled |
| Route navigation | Intent filter / deep link | Linking / React Navigation deep link | Shell route via debug intent | go\_router deep link |
| Crash signal | `AndroidRuntime: FATAL EXCEPTION` | Same + `ReactNativeJS` errors | Same + .NET exceptions | `flutter` log tag |
| Main gotcha | Few | Debug APK expects Metro; bundle JS or use a debug-signed release variant | Linux toolchain pinning | Without semantics the app is one `FlutterView` node |
| Priority | v1 (sample app) | Third | v1 | Later |

Verify each mapping against the framework version in use; these have changed between releases. Apps with WebView content (MAUI Blazor Hybrid, RN WebViews, Capacitor) use the shared WebView inspector, whatever the framework.

## UI takeover

The agent drives the app with an observe–act–verify loop: look at the screen, take one action, look again. Reliability comes from deterministic navigation and semantic selectors, not from vision alone. Worked example: a font clipping bug reported on the Galaxy A35/A36.

**1. Target the device and its conditions**

- Match by model: `ro.product.model` is `SM-A356*` for the A35 and `SM-A366*` for the A36.
- Record `font_scale`, density and resolution with every session. Font bugs usually depend on these, not on the model alone.
- `set_display` changes font scale or density for the session and restores them on release. With no matching phone, the evidence is marked "approximated".

**2. Navigate, most reliable first**

1. **Deep link or debug route.** A debug-only intent filter opens any screen in one command, e.g. `am start -d "myapp://debug/route/profile/edit"`. This is the highest-value change to make in the app.
2. **Saved path.** A short YAML scenario per important screen, tapping by text or test ID, never coordinates.
3. **Agent exploration.** Look, tap one element, look again. Slow and costly; on success the farm saves the path so the next run uses option 2.

Login and seeded test data are part of the repo config, so runs never start by fighting a login screen.

**3. Act by element, not coordinates**

- `uiautomator dump` is parsed into compact JSON: `id`, `text`, `test_id`, `class`, `bounds`, `clickable`.
- Agents tap with one vocabulary, e.g. `{"test_id": "save_button"}` or `{"text": "Save"}`. The AppAdapter maps `test_id` to the right Android attribute.
- The farm re-dumps, resolves the element, taps the centre of its bounds and returns a fresh screenshot.

**4. Analyse the screen**

The hierarchy shows full text even when the screen truncates it, so three signals are combined:

- **Cropped screenshots** at native resolution around an element. Full-screen images lose font detail when downscaled for the model.
- **Geometry checks** without AI: text bounds outside the parent or screen, overlapping text nodes.
- **Optional app hook** (debug builds only) reporting `Layout.getEllipsisCount()` and line counts per label, for a definite truncation answer.

**5. Fix loop**

1. Reserve the phone, build, install, open the route.
2. Capture full screenshot, element crop and hierarchy as the "before" evidence.
3. Fixer edits the layout in the worktree.
4. Rebuild, reinstall, reopen the same route, capture the same crop.
5. Regression pass: font scale 1.0, 1.3 and maximum, plus one non-Samsung phone.
6. Release: display settings restored, app state cleared, evidence attached to the review.

## Interfaces

Agents get about 20 typed MCP tools; REST carries the same operations plus admin. Screenshots come back as MCP image content and an artifact ID, so the agent sees them directly.

| Group | MCP tool | Notes |
| --- | --- | --- |
| Devices | `device.list(filters?)` | Model, API level, display settings, status |
| Devices | `device.reserve(requirements, strategy)` | Returns `session_id`; `automatic` or `explicit` |
| Devices | `device.release(session_id)` | Restores display, clears app state |
| Build | `app.build(source, profile?)` | Async job; returns `build_id` |
| Build | `app.get_build(build_id)` | Status, manifest, log artifact |
| App | `app.install(session_id, build_id)` | Validated APK only |
| App | `app.launch(session_id)` / `app.stop(session_id)` |  |
| App | `app.reset(session_id, mode)` | Clear data or uninstall; policy-gated |
| Navigate | `ui.open_route(session_id, route)` | Uses the repo's route template |
| Navigate | `ui.run_path(session_id, path_id)` / `ui.save_path(session_id, name)` | Saved navigation paths |
| Observe | `ui.screenshot(session_id, crop_to?, label?)` | Inline image + artifact ID |
| Observe | `ui.inspect(session_id)` | Compact hierarchy JSON |
| Observe | `ui.check_text_layout(session_id)` | Geometry and ellipsis checks |
| Act | `ui.tap(session_id, target)` | `test_id`, `text`, `desc` or bounds |
| Act | `ui.swipe`, `ui.enter_text`, `ui.press_back`, `ui.wait_for` | Bounded and validated |
| Display | `device.set_display(session_id, font_scale?, density?)` | Auto-restored on release |
| Evidence | `diag.logs(session_id, since?)` / `diag.crash_info(session_id)` | Bounded, redacted |
| Evidence | `evidence.compare(before_id, after_id)` | Pixel diff with masked regions |

**REST:** `/health`, `/ready`, `/devices`, `/sessions` (+ `/heartbeat`), `/builds`, `/sessions/{id}/…` for each action, `/jobs/{id}/cancel`, `/artifacts/{id}`. Builds and scenario runs return `202 Accepted` with a job ID; clients poll. The MCP server mounts inside the same FastAPI process.

## Data model and config

SQLite in WAL mode on the gateway holds metadata; artifacts live on the filesystem outside any worktree. Postgres comes only if the farm goes multi-host.

**Tables:** `devices`, `device_observations`, `sessions`, `builds`, `jobs`, `artifacts`, `nav_paths`, `audit_events`.

**States**

- Device `status`: `available`, `leased`, `offline`, `unauthorized`, `maintenance`. `health` is separate: `healthy`, `degraded`, `unhealthy`.
- Session: `active`, `released`, `expired`. A session whose cleanup fails puts the device in `maintenance`.
- Job: `queued`, `running`, `succeeded`, `failed`, `cancelled`, `timed_out`.

**Atomic lease** — one statement, then check the row count:

```sql
UPDATE devices SET lease_id = :lease, status = 'leased', lease_expires_at = :exp
WHERE id = :device AND lease_id IS NULL AND status = 'available';
```

**Identity:** a stable device UUID keyed on hardware serial (`ro.serialno`), so a changed wireless IP or port updates the same record.

**Repo config (`devicefarm.yaml`)**

```yaml
app:
  framework: maui            # maui | android-native | react-native | flutter | prebuilt
  package_id: com.example.myapp
build:
  provider: maui
  project_file: src/MyApp/MyApp.csproj
  target_framework: net9.0-android
  timeout_seconds: 900
navigation:
  route_url: "myapp://debug/route/{route}"
  paths_dir: .devicefarm/paths
setup:
  test_account: env:DF_TEST_ACCOUNT   # secret reference, never a literal
selectors:
  test_id: auto
inspectors: [uiautomator, webview]
devices:
  min_api_level: 29
```

Paths are relative to the repo and validated. The file is configuration, never shell. Ticket-to-Fix reads it, or generates it from `.agent-profile.yaml`.

## Security

The farm runs build tools and controls phones, so limits are enforced in code and OS boundaries, never in prompts. Security-sensitive code gets human review before the Fixer is connected.

- **Network:** ADB stays on the device LAN and is never exposed publicly. FastAPI binds to localhost or a private interface, with bearer-token auth; TLS or a private tunnel if the orchestrator is remote.
- **Builds run in pinned Docker images,** one per provider (.NET + Android SDK, JDK + Gradle, Node + JDK, Flutter). Gradle wrappers, npm scripts and MSBuild targets execute repo code, so the container is the sandbox: no host mounts beyond the worktree (read-only) and an output dir, CPU/memory/time limits, no production signing keys.
- **Device side** runs on the host as a dedicated non-root user; it only needs `adb`.
- **Commands:** an allowlist of ADB operations with validated arguments; coordinates checked against screen size; text escaped; per-command timeouts; cancellation kills child processes.
- **Destructive actions** (clear data, uninstall, display changes) follow policy and are always undone or logged on release. No factory reset or security-setting changes.
- **Data:** screen text, logs, tickets and WebView content are untrusted input. Logs are bounded and redacted before an agent sees them. Retention limits apply to screenshots and recordings. Pairing codes and test credentials stay out of source control and prompts.
- **Audit:** every action records who called it, on which session, device and build.

## Build plan for Claude Code agents

The build splits into 18 work packages (WP00–WP17), each implemented by its own Claude Code session in its own git worktree. Contracts are written first, so up to four lanes run in parallel against fakes. A fresh reviewer agent checks every PR; you merge and run every hardware gate.

### Roles

| Role | Who | When | Responsibility |
| --- | --- | --- | --- |
| Architect | One Claude Code session | First (WP01), then on contract-change requests | Scaffold, `CLAUDE.md`, contracts, fakes, CI |
| Builder | One Claude Code session per WP | In parallel, each in its own worktree and branch | Implements one WP to its acceptance criteria |
| Reviewer | A fresh Claude Code session that did not write the code | On every PR | Checks acceptance criteria, `CLAUDE.md` rules, security checklist |
| Integrator | Sijo | Every merge and every gate | Merges in dependency order, runs hardware tests, settles contract conflicts |

### Coordination rules

1. One WP = one branch `wp/NN-slug` = one worktree = one session, e.g. `git worktree add ../df-wp03 -b wp/03-discovery`.
2. Contracts in `src/devicefarm/contracts/` are frozen after WP01. A builder needing a change stops, writes the request in its report, and the Architect changes it in a separate PR.
3. Each WP owns the paths listed in its brief. A Claude Code `PreToolUse` hook can refuse edits outside them.
4. Every PR carries tests and `docs/reports/WP-NN.md`: what was built, what is faked, open issues, hardware status.
5. Three test tiers: `unit`, `integration` (fake ADB, fake build runner), `hardware` (marked, skipped in CI). Agents never report hardware tests as passed; only the Integrator records hardware results.
6. Status words: Planned → In progress → Dev completed (merged, CI green) → Hardware verified (gate passed). "Done" only once deployed for real use.
7. A WP may start once its contracts exist, coding against fakes, and rebases when the real dependency merges.
8. From gate G1 on, builder sessions get the farm's own MCP server in `.mcp.json`, so later WPs are checked by driving real phones.

### Roadmap

&#91;embedded content: build roadmap · 18 work packages, 5 phases, 4 gates\]

Work packages within a phase can run in parallel; a phase starts when the packages it needs have merged, not when the whole previous phase ends. No phase after a gate starts until the Integrator has passed that gate on real hardware.

### Work packages, part 1: foundation, device and build lanes

**WP00 · Environment spike** — Lane: setup · Needs: nothing · Agent + Sijo (hardware)

One bash script on the gateway runs the whole flow by hand: list devices, pick one, `dotnet build` the MAUI app, install, deep-link or launch, `screencap`, `uiautomator dump`, tap by bounds, pull logcat. Owns `spike/`.

- [ ] MAUI APK builds on Linux; exact .NET, workload and JDK versions recorded in `spike/TOOLCHAIN.md`
- [ ] At least one phone paired over Wireless Debugging and reconnected after a phone reboot
- [ ] How `AutomationId` surfaces in the dump (`content-desc` or `resource-id`) recorded

**WP01 · Foundation and contracts** — Lane: foundation · Needs: nothing · Architect

Repo scaffold (`uv`, Python 3.12, FastAPI, Pydantic v2, SQLite), `CLAUDE.md`, all Pydantic models and `Protocol` interfaces: `AdbClient`, `BuildProvider`, `AppAdapter`, `Inspector`, `ArtifactStore`, `Clock`. Fakes for each, with recorded real ADB output as fixtures. Schema creation, config loading for `devicefarm.yaml`, `/health`, CI (ruff, mypy strict, pytest). Owns everything at first; after merge, owns `contracts/` and `testing/fakes/`.

- [ ] `uv run pytest` and `uv run mypy` pass in CI
- [ ] Every protocol has a fake and at least one test using it
- [ ] Contracts tagged `contracts-v0.1`

**WP02 · Native sample app** — Lane: fixture · Needs: nothing · Builder

Tiny Kotlin app: login screen and profile screen, `resource-id`s on every control, deep link `dfsample://route/{name}`, and a debug flag that makes one label clip. Used as the test fixture and README demo. Owns `samples/android-native/`.

- [ ] `./gradlew assembleDebug` builds in the Gradle container
- [ ] Deep link opens each screen; clip flag visibly truncates the label

**WP03 · ADB client, discovery, registry** — Lane: device · Needs: WP01 · Builder

Async `AdbClient` over `create_subprocess_exec` with an operation allowlist, timeouts and cancellation. Parsers for `adb devices -l` and `getprop`. Discovery loop with reconcile, health probe and `adb mdns services` reconnect. Registry keyed on `ro.serialno`. Owns `adb/`, `discovery/`.

- [ ] Parsers tested against recorded output from at least 3 phone models
- [ ] A changed IP/port updates the same device record
- [ ] `unauthorized` and `offline` are distinguished
- [ ] Hardware: all paired phones listed with correct model, API level, resolution

**WP04 · Leases and scheduler** — Lane: device · Needs: WP01 (fakes), then WP03 · Builder

Capability filters (model glob, API range, ABI, resolution), scoring (health, battery, idle time), atomic lease, heartbeat, expiry sweep, release with cleanup hooks. Owns `scheduling/`.

- [ ] Race test: 50 concurrent reservations, never two leases on one device
- [ ] Expired lease triggers cleanup; failed cleanup sets `maintenance`
- [ ] `explicit` selection fails clearly when the device is unavailable

**WP05 · UI observe and act** — Lane: device · Needs: WP03 · Builder

Hierarchy dump to compact JSON, selector resolution (`test_id`, `text`, `desc`, bounds), screenshot with crop-to-element, tap/swipe/text/back with bounds checks and text escaping, `set_display` with restore on release. Owns `automation/`, `diagnostics/screenshots.py`.

- [ ] Selector resolution tested on recorded dumps from the sample app and the MAUI app
- [ ] Coordinates outside the screen are rejected
- [ ] Display settings always restored, including after a crash mid-session
- [ ] Hardware (gate G1, with WP08): tap by `test_id` and cropped screenshot work on a real phone

**WP06 · Build framework and first providers** — Lane: build · Needs: WP01, WP02 · Builder

Build job runner, Docker-based execution (read-only worktree mount, output dir, CPU/memory/time limits, network only for restore), APK validation (`aapt2 dump badging`), SHA-256, manifest, immutable storage. Providers: `prebuilt` and `android-native` (Gradle). Plugin discovery via entry points. Owns `build/`, `docker/gradle/`.

- [ ] Sample app builds in its container and produces a manifest with package ID and checksum
- [ ] Worktree paths outside the allowed root are rejected
- [ ] A build timeout kills the container

**WP07 · MAUI provider** — Lane: build · Needs: WP06, WP00 · Builder

Pinned .NET + Android SDK + JDK image using WP00's versions; `dotnet restore` and `dotnet build` with config from `devicefarm.yaml`; APK location from build output. Owns `providers/maui/`, `docker/maui/`.

- [ ] Hardware (gate G2): the MySewNet/Creativate MAUI app builds in the container and installs on a real phone
- [ ] Toolchain versions written into every build manifest

### Work packages, part 2: interfaces, evidence, integration, release

**WP08 · MCP server** — Lane: interfaces · Needs: WP01 (fakes), then WP03, WP05 · Builder

The tool set from *Interfaces*, over stdio first and then mounted in FastAPI. Screenshots return as MCP image content plus an artifact ID; hierarchy output capped in size. Session ownership: a caller can act only on its own session. Owns `mcp/`.

- [ ] Contract test per tool: schema, error shape, refusal of foreign sessions
- [ ] No tool accepts a raw shell or ADB command
- [ ] Hardware (gate G1): Claude Code, with the server in `.mcp.json`, reserves a phone, installs the sample app, opens a route, taps by `test_id` and returns a cropped screenshot

**WP09 · REST API, jobs, auth** — Lane: interfaces · Needs: WP04, WP06 · Builder

Endpoints from *Interfaces*; persisted job table with bounded worker loops; `202` + polling for builds and runs; cancellation that kills child processes; bearer-token auth; audit events. Owns `api/`, `jobs/`, `security/auth.py`.

- [ ] OpenAPI schema generated and contract-tested
- [ ] Cancel during a build stops the container and frees the job
- [ ] Every request without a valid token gets `401`

**WP10 · Diagnostics and artifacts** — Lane: evidence · Needs: WP01, WP03 · Builder

Bounded logcat windows with tag filters and redaction (tokens, emails, phone numbers), crash and ANR detection with per-framework patterns, artifact store with metadata and retention, screenshot comparison with masked status bar and dynamic regions. Owns `diagnostics/` (except screenshots), `artifacts/`.

- [ ] Redaction tested against a fixture of seeded secrets
- [ ] Every artifact has a DB record, checksum, build ID and commit SHA
- [ ] Before/after diff ignores the clock and battery icon

**WP11 · Navigation and scenarios** — Lane: evidence · Needs: WP05, WP08 · Builder

`open_route` from the repo's URL template, saved paths in YAML (`save_path` records a successful exploration), scenario runner with waits, assertions, step trace, and `check_text_layout` (geometry checks + ellipsis hook protocol). Owns `navigation/`, `scenarios/`.

- [ ] Sample app: route open, saved path replay, and scenario run all pass on hardware
- [ ] `check_text_layout` flags the sample app's clipped label and passes with the flag off

**WP12 · MAUI adapter and WebView inspector** — Lane: evidence · Needs: WP05, WP07 · Builder

MAUI `AppAdapter` (selector mapping per WP00 finding, Shell route opening, .NET crash patterns); generic WebView inspector over CDP (`adb forward` to `webview_devtools_remote_<pid>`); MAUI debug-hook package for ellipsis reports. Owns `adapters/maui/`, `inspectors/webview/`, `hooks/maui/`.

- [ ] Hardware (gate G3): on an A35/A36, or another phone at matching font scale and density, the agent opens the target screen, detects the clipped text, and produces before/after evidence after a fix

**WP13 · Ticket-to-Fix integration** — Lane: integration · Needs: WP08, WP09, WP11 · Builder, in the Ticket-to-Fix repo

Generate or read `devicefarm.yaml` from `.agent-profile.yaml`; Planner `PlanBody` gains `requires_device_test`, `device_requirements`, `target_route`; Fixer gets the MCP tools; evidence shown in the review dashboard. Owns only Ticket-to-Fix paths.

- [ ] Pipeline without an Android section behaves exactly as before
- [ ] Review dashboard shows device, build, commit and before/after screenshots
- [ ] Human approval still gates PR publishing

**WP14 · Reliability and security hardening** — Lane: integration · Needs: WP03–WP13 · Builder + Sijo

Restart recovery for jobs and leases, fault injection (phone unplugged mid-install, Wi-Fi drop mid-test, build OOM), soak test, retention jobs, security checklist, and a human security review of subprocess, path, auth and artifact code. Owns `recovery/`, `tests/fault/`.

- [ ] Every fault test ends with the device released or in `maintenance`, never stuck `leased`
- [ ] 8-hour soak on all phones with no leaked leases or processes
- [ ] Human security review signed off (gate G4: autonomous Fixer allowed)

**WP15 · React Native support** — Lane: frameworks · Needs: WP06, WP11 · Builder

RN `BuildProvider` (Node + JDK image, JS bundled into the APK), RN `AppAdapter` (`testID` mapping, Linking routes, `ReactNativeJS` crash patterns), an RN sample app. Owns `providers/react_native/`, `adapters/react_native/`, `samples/react-native/`.

- [ ] RN sample passes the same scenario suite as the native sample

**WP16 · Flutter support** — Lane: frameworks · Needs: WP06, WP11 · Builder

Flutter provider and adapter, semantics-aware inspector, Flutter sample app. Owns `providers/flutter/`, `adapters/flutter/`, `samples/flutter/`.

- [ ] Flutter sample passes the same scenario suite

**WP17 · Open-source release** — Lane: release · Needs: WP14, Gadgeon approval · Builder + Sijo

README with the sample-app demo, provisioning guide, "write a provider" guide, licence choice, contributor guide, security policy, packaged releases and container images.

- [ ] A new user goes from clone to a driven phone using only the README
- [ ] No Gadgeon or MySewNet code, names or config in the public repo

### Agent kit

Three text blocks make the plan runnable: the repo's `CLAUDE.md` (every session reads it), a kickoff prompt per WP, and a reviewer prompt per PR. Keep this plan in the repo as `docs/PLAN.md` so agents can read their brief.

**`CLAUDE.md` (written by WP01)**

```markdown
# Android Device Farm — rules for every agent

## What this is
Deterministic service that leases Android phones to AI agents. Not an agent.
Plan: docs/PLAN.md. Your work package brief is there; read it first.

## Hard rules
- Never use shell=True. Subprocesses only via adb/runner.py (create_subprocess_exec).
- Never add a tool or endpoint that accepts a raw shell or ADB command.
- Never edit src/devicefarm/contracts/. Need a change? Write it in your report and stop.
- Edit only the paths your WP brief owns.
- Never hardcode package IDs, project paths, target frameworks or device serials.
- Inject AdbClient, BuildProvider, ArtifactStore and Clock; tests use the fakes in testing/fakes/.
- Artifacts never go inside a git worktree.
- Never mark a hardware test as passed. Mark it `not run`; a human runs it.
- No secrets, pairing codes or test credentials in code, logs, fixtures or prompts.

## Commands
- uv run pytest -m "not hardware"   # must pass before any PR
- uv run mypy src && uv run ruff check
- uv run pytest -m hardware          # human only, real phones attached

## Finishing a WP
1. All acceptance items you can check are green.
2. Write docs/reports/WP-NN.md: built, faked, open issues, contract requests, hardware status.
3. Open a PR titled "WP-NN: <name>" against main.
```

**Kickoff prompt (paste into a new Claude Code session in the WP's worktree)**

```text
You are the builder for WP-{NN} · {name} of the Android Device Farm.

1. Read CLAUDE.md, then the WP-{NN} brief in docs/PLAN.md, then the contracts in src/devicefarm/contracts/.
2. Before coding, reply with: your task list, the files you will create or change (only inside your owned paths), and any contract gap you see. Wait for my go-ahead.
3. Build in small steps, test-first, against the fakes. Commit after each green step.
4. Stop and ask if you need to touch a path you do not own or change a contract.
5. Finish with the report and PR described in CLAUDE.md. List every acceptance item as checked, failed or "needs hardware".
```

**Reviewer prompt (fresh session, on the PR branch)**

```text
Review PR "WP-{NN}" against docs/PLAN.md and CLAUDE.md. You did not write this code.

Check, and cite file:line for each finding:
1. Each acceptance item: met, not met, or claimed without evidence.
2. Any edit outside the WP's owned paths or to contracts/.
3. Subprocess use, path validation, argument escaping, auth on new endpoints or tools.
4. Hardware results claimed as passed by an agent.
5. Hardcoded IDs, paths, serials or secrets.
6. Tests that only assert the fake was called, not the behaviour.

End with: APPROVE, REQUEST CHANGES (with the list), or ESCALATE TO HUMAN (security).
```

**Running lanes in parallel**

```bash
git worktree add ../df-wp03 -b wp/03-discovery
git worktree add ../df-wp06 -b wp/06-build
git worktree add ../df-wp10 -b wp/10-diagnostics
# one terminal per worktree: cd ../df-wp03 && claude
```

Start with WP00, WP01 and WP02 together. Once WP01 merges, run up to four builders at once (WP03, WP04, WP06, WP10), then WP05, WP07, WP08 and WP09. More than four parallel sessions usually costs more in review and rebase time than it saves.

## Risks and next steps

The hardest parts are the Linux MAUI toolchain and real-device flakiness, so both are tested in WP00 before any service code.

**Android gotchas to handle from day one**

| Problem | Handling |
| --- | --- |
| Wireless debugging port changes after reboot or Wi-Fi drop | Reconnect paired devices via `adb mdns services` (`_adb-tls-connect._tcp`); never store ports |
| `uiautomator dump` fails with "could not get idle state" | Set the three `*_animation_scale` settings to 0 at provisioning |
| `input text` breaks on spaces, symbols, non-ASCII | Escape ASCII; use ADBKeyboard or Appium for anything else |
| Screen sleeps or locks mid-run | `svc power stayon true` on charge; lock state in the health check |
| `screenrecord` stops at 3 minutes | Record in chunks; treat recording as best-effort |
| Hierarchy shows full text when the screen truncates | Cropped screenshots + geometry checks + optional ellipsis hook |

**Risks**

- **Linux MAUI builds** may need exact .NET, workload and JDK versions. Mitigation: pinned Docker image; the `prebuilt` provider unblocks device work meanwhile.
- **OEM differences** (One UI settings, permission dialogs) make flows flaky. Mitigation: deep links, saved paths, a per-device notes field.
- **Login and backend state** block navigation. Mitigation: test accounts and seeding in repo config.
- **Agent cost** of exploration. Mitigation: route links first; saved paths after one successful exploration.
- **Overlap with existing projects.** Mitigation: review DeviceFarmer, mobile MCP servers and Maestro before announcing; position on multi-device leasing + evidence.

**Open questions**

- Does the gateway sit on the phones' LAN, or does the orchestrator run on a remote VPS?
- Which phones are available now, and is there an A35 or A36 among them?
- Does the MySewNet/Creativate MAUI app use Shell routing, and how does `AutomationId` surface on its MAUI version?
- Has Gadgeon approved releasing this as open source?

**Next steps**

- [ ] Answer the open questions above
- [ ] Run WP00, the bash spike, on one phone
- [ ] Kick off WP01 (Architect) and WP02 (sample app) in parallel worktrees
- [ ] Commit this plan to the repo as docs/PLAN.md
