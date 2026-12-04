# Handoff — state at end of day 2026-12-04

Verified from git or agent reports on that day. Nothing is pushed. All agents are stopped.

## 1. Merge first (Integrator, you)

`main` was at `59bd208`. Two branches are ready:

```bash
cd /home/sijosam1/Desktop/work/adb-devices
/tmp/claude-1000/-home-sijosam1-Desktop-work-adb-devices/97c048f4-19e7-4ba4-8784-63dda9de1ab6/scratchpad/integrate.sh architect/contract-followups wp/05-ui-observe-act
```

The script switches to main, creates `integrate/<date>`, runs `git merge --no-ff` for each branch, runs the gate, then `git merge --ff-only` into main. The `wp-ownership` pre-commit hook false-positives on `integrate/...`. If it stops there after the gate is otherwise green: `git switch main && git merge --ff-only integrate/<date> && git branch -d integrate/<date>`.

| Branch | Head | State |
| --- | --- | --- |
| `architect/contract-followups` | `63d2996` | Reviewed. Unique `devices.adb_serial` (migration 2); `AdbParseError` moved to `contracts/errors.py`; registry dead-branch cleanup; migration 3 (`jobs.owner`, `jobs.payload_json`, index `jobs_by_owner`); `security/__init__.py`. 919 tests per the architect. |
| `wp/05-ui-observe-act` | `7b6fb3d` | Reviewed and security-reviewed, SECURE. 1026 tests, bandit clean. Fixtures synthetic. |

Then tag `contracts-v0.1` (or `contracts-v0.2` if v0.1 was already tagged).

## 2. Stopped mid-work: WP09 (`wp/09-rest-api`, worktree `../df-wp09`)

Head `3e22296`, plus a staged, uncommitted change to `docs/reports/WP-09.md`. Builder was stopped during its first fix round.
- Done in `3e22296`: request body bound, per-caller job cap, no build kept for a cancelled job, host paths out of job errors, audit before acting.
- Unconfirmed from the first fix list (check each in code): IntegrityError narrowing; wrong docstrings (`routes.py` ~326, `schemas.py` ~51); sha256 token comparison; read-path locking and bare `create_task` in `runner.py`; `finish()` bare `ValueError`; `target_framework` pattern and field `max_length`.
- Not started, the ownership round (decision: per-caller ownership):
  1. Rebase onto merged `main`.
  2. `BuildSubmission` gets `owner` and request params; `submit_build` inserts `owner` and `payload_json`.
  3. `JobRecord` gets `owner` and `payload_json`; `get_job` and `cancel` take `caller` and use `WHERE id = ? AND owner = ?`; other callers get the same not-found error.
  4. `get_build` joins `jobs` via `builds.job_id` and checks `jobs.owner`; log and artifact routes go through it.
  5. Replace `fail_interrupted` with re-queue of queued jobs that have a payload; running jobs and legacy `~unowned` jobs fail as `job_interrupted`.
  6. `BearerAuthenticator` validates caller names (`^[a-z0-9][a-z0-9_.-]{0,63}$`, reject a leading `~`), test that `~unowned` is rejected.
  7. Test fixtures inserting into `jobs` supply `owner`.
- Then reviewer plus security reviewer on the delta, then merge.
- Open contract request: mount `create_api` in WP01 `app.py` (four separate SQLite connections, authenticator from operator tokens, unique ID factories, `JobRunner.running()` in the lifespan). Nothing serves the API until this is done; needs your sign-off.

## 3. Work packages

| WP | Status |
| --- | --- |
| WP01, WP03, WP04, WP06, WP10 | On `main` |
| WP05 | Ready to merge |
| WP09 | Mid-fix |
| WP02 sample app | `wp/02-native-sample-app` at `cde2618`; never compiled or reviewed (Android SDK download too slow) |
| WP00 environment spike | Yours; hardware; blocks WP07 |
| WP07 MAUI provider | Blocked on WP00 |
| WP08 MCP server | Needs WP03 and WP05; can start once WP05 is on main |
| WP11 onward | Needs WP05 and WP08; see `docs/PLAN.md` |

## 4. Follow-ups from reviews (not started)

- Flaky: `test_timeout_kills_grandchildren_too` (WP06, `tests/unit/test_build_process.py`); `test_timeout_kills_the_whole_process_group` and `test_cancellation_kills_the_process_group` (WP03, `tests/unit/adb/test_runner.py`). Intermittent `ProcessLookupError` under load.
- WP05: open the journal directory once with `O_DIRECTORY|O_NOFOLLOW` and use `dir_fd`; replace the copied PNG decoder with a public WP10 one; mode check is exactly 0o700 (consider rejecting only group/other write bits); no minimum font scale on replay; landscape taps may be rejected by `wm size`; `DisplayGuard.restore`/`restore_pending` not wired into session release and start-up (WP04/WP08).
- WP06: size cap is post-run only (quota'd filesystem needed); container uid must equal farm uid (hardware); failed `docker rm -f` is `TODO(WP-14)`; stored build logs are unredacted (WP09 redacts when serving).
- WP10: `SqliteArtifactStore` takes a fifth arg `new_id` (wire `lambda: f"art-{uuid.uuid4().hex}"`); .NET, React Native and Flutter crash markers need hardware; crash events are untrusted evidence.
- WP03 accepted risks: install TOCTOU; clone takeover of an unleased, unlisted record; quarantine DoS needs physical or network access.
- `integrate.sh`: skip the `wp-ownership` hook on `integrate/...` or name the branch `architect/integrate-...`.

## 5. Yours

- Hardware gates G1–G4 and WP00. Never mark hardware tests passed from fixtures.
- Make the CI ownership job a required status check on `main`.
- Pin the Dockerfile base-image digest (`@sha256:REPLACE_WITH_DIGEST`).
- Operator setup: internal docker network and egress proxy; quota'd filesystem for `output_root`.
- Replace synthetic fixtures with recordings (adb output, WP05 UI dumps from the sample app and a MAUI app; MAUI `AutomationId` to `content-desc` is a guess until WP00).
- Optionally copy the skill-off keys into `~/.claude/settings.json`.
- `Co-Authored-By` trailers: absent on later commits by your memory rule, present on earlier ones; left alone.

## 6. Resume

1. Run the merge; confirm `git log --oneline main` shows both merge commits.
2. Tag the contracts version.
3. Resume WP09 from `../df-wp09` (rebase, finish section 2, review). WP08 can start in parallel once WP05 is on main.
4. Per WP: builder in its own worktree, then reviewer plus security reviewer in parallel, one combined fix list, narrow delta review, you merge.
