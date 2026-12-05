# Delivery decision: sequencing the remaining work packages

Written by the Architect session. Decides the order and the stopping condition for
finishing `docs/PLAN.md` after WP01–06 and WP08–10 merged.

## What "1:1 parity" can and cannot mean here

The plan gates on hardware. `AGENTS.md` is explicit: *"Never mark a hardware test as passed.
Mark it `not run`; a human runs it"* and *"No phase after a gate starts until the Integrator
has passed that gate on real hardware."*

So parity is defined as: **every acceptance item either passes on this host, or carries an
explicit `needs hardware` / `blocked` status with the reason.** No item is silently dropped,
and none is claimed as passed without an observed run. `docs/reports/WP-NN.md` per WP, and
the PR body, carry that status table.

## Host capability, measured (not assumed)

| Tool | Present | Note |
| --- | --- | --- |
| JDK | 24.0.1 (Homebrew) | not the 17 the Gradle image pins; matters for WP02/WP06 |
| `dotnet` | 10.0.301 | **no `maui-android` workload installed** → WP07 cannot be verified here |
| Docker | installed | WP06 builds run in containers |
| Node | 24.22.2 | WP15 needs it |
| Flutter | **not installed** | WP16 cannot be verified here |
| Android SDK | `platforms/android-34`, `android-35`; `build-tools/34.0.0`, `35.0.0` | matches WP02's target |
| Real phones | none attached | every hardware item is `not run` |

Baseline before this work: `uv run pytest -m "not hardware"` → **1475 passed** in 48 s.

## Order and why

Dependencies come from the briefs. A WP starts only when the WPs it needs are merged.

| Seq | WP | Why here | Realistic outcome on this host |
| --- | --- | --- | --- |
| 1 | **WP11** navigation/scenarios | needs WP05+WP08, both merged; unblocks the `ui.save_path`/`run_path`/`check_text_layout` gap | code + tests; 2 hardware items `not run` |
| 2 | **WP02** sample app | WP06 landed but nothing was ever compiled; WP12/15/16 and gate G1 all need a real APK | `assembleDebug` is verifiable here; deep-link check `needs hardware` |
| 3 | **WP12** MAUI adapter + WebView | needs WP05+WP07; the CDP inspector and adapter are device-independent code | code + tests; gate G3 `needs hardware` |
| 4 | **WP07** MAUI provider | needs WP06+WP00; image is writable, but no MAUI workload on the host | code + Dockerfile; build verification `blocked` (no workload) |
| 5 | **WP15** React Native | needs WP06+WP11; Node present | code + tests if `npm install` reaches the network; hardware `not run` |
| 6 | **WP16** Flutter | needs WP06+WP11; Flutter absent | code + tests only; build verification `blocked` (no Flutter SDK) |
| 7 | **WP14** reliability/hardening | needs WP03–13; restart recovery and fault injection are testable against fakes | code + fault tests; soak and G4 `needs hardware` |
| — | **WP00** spike | needs a paired phone over Wireless Debugging | `blocked`: no device |
| — | **WP13** Ticket-to-Fix | lives in another repo | out of scope for this repository |
| — | **WP17** release | needs WP14 + Gadgeon approval | not before WP14 |

## Stopping condition

The goal is reached when, for every WP in the table above that this host can execute, there
is a branch `wp/NN-slug`, a report `docs/reports/WP-NN.md` with an honest status per
acceptance item, and `uv run pytest -m "not hardware"`, `mypy src`, `ruff check` and
`ruff format --check` all pass on that branch. WPs marked `blocked` above stop at
"code written, verification impossible here, reason recorded".

## Agent configuration

`.claude/agents/*.md` had `model: sonnet` / `model: opus`, which pi cannot resolve, and
pi reads project agents only from `.pi/agents/`. Both are now set to
`deepseek-v4.1-flash:cloud` (the only DeepSeek id that exists in `models.json`;
`deepseek/deepseek-v4.1-flash-1017` does not). `.pi/agents/` holds pi-native copies with
lowercase tool names; `.claude/agents/` stays the format `AGENTS.md` and the slash
commands reference.

## Contract requests still open

1. **WP11 kickoff:** MCP tool registration hook, written in `docs/reports/WP-11.md`.
   Decided here: take **option A** (`register_navigation_tools` in `navigation/tools.py`,
   one call added in `create_mcp_server`). `mcp/` keeps its owner; later framework WPs
   reuse the hook instead of editing it.
2. **WP08:** `foreground_package` and `clear_logcat` on `AdbClient`, plus a durable
   installed-packages table. These block the production `McpServices` composition root and
   gate G1. Both ADB operations must be written from a device recording, so they are
   `needs hardware` and are **not** implemented from a guessed `dumpsys` format.
