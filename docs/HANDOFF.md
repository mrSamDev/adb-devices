# Handoff — state at end of day 2026-12-04

Everything is merged and pushed. `origin/main` is at `df34279` (gate green: 1197 tests, mypy, ruff, bandit, pre-commit). Tag `contracts-v0.1` is on `d0c248a` (schema v3, `AdbParseError` in contracts). All agents are stopped.

## 1. Merged, but not finished

Both branches below went into `main` ahead of review so there is one starting point. Do not deploy from `main` until the first one is done.

### WP09 REST API, jobs, auth — needs the ownership round and a review

No worktree or branch exists for it any more (the old `wp/09-rest-api` branch was merged and deleted). Create `../df-wp09` on a new branch `wp/09-ownership` off `main` when you start.
- In `main` and fixed: request body bound, per-caller job cap, no build kept for a cancelled job, host paths kept out of job errors, audit before acting.
- Fixes from the first security review not confirmed done (check each in code): `IntegrityError` narrowing in `jobs/store.py`; wrong docstrings (`api/routes.py` ~326 cancel order, `api/schemas.py` ~51 worktree confinement); sha256 comparison of tokens so the compare is length independent; unlocked reads in `get_job`/`get_build` and bare `asyncio.create_task` in `runner.py`; bare `ValueError` in `finish()`; `target_framework` pattern and `max_length` on string fields.
- Ownership round (decision made: per-caller ownership). Migration 3 already added `jobs.owner` (default `~unowned`), `jobs.payload_json` and index `jobs_by_owner`; there is deliberately no `builds.owner`.
  1. `BuildSubmission` gets `owner` and the request parameters; `JobStore.submit_build` inserts `owner` and `payload_json`.
  2. `JobRecord` gets `owner` and `payload_json`; `get_job` and `cancel` take `caller` and use `WHERE id = ? AND owner = ?`; another caller's job gives the same not-found error as a missing one.
  3. `get_build` joins `jobs` on `builds.job_id` and checks `jobs.owner`; the log and artifact routes go through it.
  4. Replace `fail_interrupted` with re-queueing queued jobs that have a payload; running jobs and legacy `~unowned` jobs still fail as `job_interrupted`.
  5. `BearerAuthenticator` validates caller names (`^[a-z0-9][a-z0-9_.-]{0,63}$`, reject a leading `~`) and has a test that `~unowned` is rejected. The migration comment depends on this rule.
  6. Test fixtures that insert into `jobs` supply `owner`.
- Then: reviewer plus security reviewer on the delta, then merge.
- Done on `architect/mount-api` (not merged; approved by the Integrator in the session): `app.py` mounts `create_api` and owns the lifespan; see `docs/reports/WP-01.md`, section "Mount the API". Not wired: the MCP server, `DisplayGuard`, the discovery loop and `LeaseService.sweep_expired` (so `/devices` is always `[]` and an expired lease keeps its device until swept). No entry point or loader builds `ServerConfig`. Artifact retention is `{}` (keep forever). Startup does synchronous filesystem I/O on the event loop.

### WP02 native sample app — never compiled, never reviewed

`samples/android-native/` (Gradle 8.9, AGP 8.5.2, Kotlin 2.0.20, compileSdk 34, deep links `dfsample://route/{login,profile}`).
- `gradle/wrapper/gradle-wrapper.jar` (43 KB binary) is unverified. sha256 `498495120a03b9a6ab5d155f5de3c8f0d986a449153702fb80fc80e134484f17`. Compare with the official Gradle 8.9 wrapper checksum before anyone runs `./gradlew`.
- Needs a first compile (Android SDK was too slow to download) and a reviewer pass.

## 2. Work packages

| WP | Status |
| --- | --- |
| WP01, WP03, WP04, WP05, WP06, WP10 | On `main`, reviewed. Hardware items `needs hardware`. |
| WP09 | On `main`, mid-fix (above) |
| WP02 | On `main`, unreviewed (above) |
| WP00 environment spike | Yours; hardware; blocks WP07 |
| WP07 MAUI provider | Blocked on WP00 |
| WP08 MCP server | Needs WP03 and WP05, both on `main`; can start now |
| WP11 onward | Need WP05 and WP08; see `docs/PLAN.md` |

## 3. Follow-ups from reviews (not started)

- Flaky tests, intermittent `ProcessLookupError` under load: `tests/unit/test_build_process.py::test_timeout_kills_grandchildren_too` (WP06); `tests/unit/adb/test_runner.py::test_timeout_kills_the_whole_process_group` and `::test_cancellation_kills_the_process_group` (WP03). Fix before relying on CI.
- WP05: open the journal directory once with `O_DIRECTORY|O_NOFOLLOW` and use `dir_fd` (check-then-open race); replace the copied PNG decoder with a public WP10 one; the mode check requires exactly 0o700 (consider rejecting only group/other write bits); no minimum font scale on journal replay; landscape taps may be rejected because `wm size` does not swap; `DisplayGuard.restore` and `restore_pending` are not wired into session release and start-up (WP04/WP08).
- WP06: size cap is post-run only (needs a quota'd filesystem); container uid must equal farm uid (hardware); failed `docker rm -f` is `TODO(WP-14)`; stored build logs are unredacted, so whatever serves them must redact (WP09 does).
- WP10: `SqliteArtifactStore` takes a fifth arg `new_id` (wire as `lambda: f"art-{uuid.uuid4().hex}"`); .NET, React Native and Flutter crash markers need hardware; crash events are untrusted evidence.
- WP03 accepted risks: install TOCTOU (apk_root writable only by builder and farm); clone takeover of an unleased, unlisted record; quarantine DoS needs physical or network access.
- Integration script: the `wp-ownership` pre-commit hook accepts only `wp/NN-*` and `architect/*` branch names, so name any integration branch `architect/integrate-<date>`. A v1 database with duplicate `adb_serial` values fails migration 2 until an operator removes them (see `docs/reports/WP-03.md`).

## 4. Yours

- Hardware gates G1–G4 and WP00. Never mark hardware tests passed from fixtures.
- Make the CI ownership job a required status check on `main`.
- Pin the Dockerfile base-image digest (`@sha256:REPLACE_WITH_DIGEST`).
- Operator setup: internal docker network and egress proxy; quota'd filesystem for `output_root`.
- Replace synthetic fixtures with recordings: adb output, WP05 UI dumps from the sample app and a MAUI app. The MAUI `AutomationId` to `content-desc` mapping is a guess until WP00.
- Optionally copy the skill-off keys (`find-skills`, `aws-core` plugin) into `~/.claude/settings.json`; they are in the project `.claude/settings.json`.
- `Co-Authored-By` trailers: absent on later commits by your memory rule, present on earlier ones; left alone.

## 5. Resume

0. Repo state: one worktree (`adb-devices`, on `main`), no other local branches, no stashes. The old worktrees `df-arch`, `df-wp02` to `df-wp10` and all merged WP and architect branches were removed after checking they were clean and fully in `main`. Each new worktree needs its own `uv sync --all-extras`.
1. Create worktrees off `main`: `git worktree add ../df-wp09 -b wp/09-ownership main` for the WP09 ownership round, and `git worktree add ../df-wp08 -b wp/08-mcp-server main` for WP08 (it can run in parallel). Check the branch name against `.devicefarm-ownership.json` before starting; the hook accepts only `wp/NN-*` and `architect/*`.
2. Per WP: builder in its own worktree, then reviewer plus security reviewer in parallel, one combined fix list, narrow delta review, you merge.
3. Agents cannot run merges or edit on `main`. Create a branch for any doc edit, then fast-forward `main` yourself after the gate.
