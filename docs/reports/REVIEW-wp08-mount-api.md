# Review — `wp/08-mcp-server` and `architect/mount-api`

Reviewer: fresh session (wrote neither branch). Date 2026-12-04.
Bases: `wp/08-mcp-server` @ `365b830` (18 commits, +3137/-2, 24 files);
`architect/mount-api` @ `5cf0b59` (20 commits, 13 files, fork point `47b4b51`).

Both were run with `uv run pytest -m "not hardware"`. Both show exactly one failure,
the already-known `tests/unit/test_wp_guard.py::test_other_worktrees_are_denied`, fixed on
`architect/fix-wp-guard-test` (`e940b52`). Nothing else is red.

## WP08 · MCP server — APPROVE

Acceptance (PLAN.md WP08):

- **Contract test per tool**: met, with evidence. 22 tools registered; `test_mcp_contract.py`
  pins the exact tool list and per-tool required/optional arguments with types and bounds,
  and proves a foreign session is refused *identically* to a missing one and changes no
  state (`sessions.py:107-118` maps `SessionForbiddenError` to `SessionNotFoundError` and
  audits both as denied). The 3 unbuilt tools are `ui.run_path`, `ui.save_path`,
  `ui.check_text_layout`, which belong to WP11 — correctly absent.
- **No raw shell/ADB command**: met. No `subprocess`, `shell=True`, `os.system`,
  `eval`/`exec` or `print` anywhere in `src/devicefarm/mcp/` (scan of all 11 modules).
  Arguments are Pydantic-bounded (`schemas.py`, `ui.py:29-39`, `evidence.py:36-51`).
- **Hardware gate G1**: correctly `not run`, and no report claims otherwise.

Security review points (I reviewed, not the security reviewer):

- Ownership is delegated to `api/sessions.owned_session` (`api/sessions.py:40-70`), which
  compares `sessions.owner` and never names the owner in the error.
- Audit is written before the action (`sessions.py:141-148`), denials included.
- `SessionGate.open` re-reads the record under the device lock (`sessions.py:80-82`), so a
  release or expiry between the first check and the act is caught.
- `require_foreground` refuses input to a session whose app is not in front
  (`sessions.py:169-182`) — this stops taps reaching the launcher or a notification.
- Per-session evidence quotas: 50 screenshots / 64 MB (`ui.py:36-38`), 1 MB inline cap,
  100k-char hierarchy cap, bounded `wait_for` attempts.

Test quality: 229 asserts across 9 files, **zero** `assert_called`/`await_count` style
assertions. Tests assert state and returned values.

API use is verified, not guessed: `mcp` was bumped `>=1.2` to `>=2.3,<3`, and the code uses
the 2.x surface (`mcp.server.mcpserver.MCPServer`, `mcp.Client`). I checked the installed
signatures: `MCPServer.call_tool(self, name, arguments, context=None)` and
`run_stdio_async` both exist and match `server.py:33-34, 98-102`. Note `mcp.server.fastmcp`
is gone in 2.x; nothing imports it. The dependency justification belongs in the report —
it is present, but the jump from 1.2 to 2.3 should be called out in the PR body.

Ownership: `tools/wp_guard.py` over the 24 changed paths is clean; all are `mcp/`, `tests/`,
the WP-08 report, `pyproject.toml` and `uv.lock`.

Findings, none blocking:

1. `server.py:34` takes `dict[str, Any]` and `Context[None, Any]` in a public signature.
   Unavoidable — it overrides an SDK method with that exact signature. Fine.
2. Uncommitted `docs/reports/WP-08.md` in the worktree: commit it before the PR or the
   report will not be in the diff.

## architect/mount-api — REQUEST CHANGES (one blocking, mechanical)

This is the WP01 composition root that the WP09 contract request asked for. It does what
was asked: `create_api` is mounted in the lifespan (`app.py:99-112`), a new
`BearerAuthenticator` comes from operator tokens, five SQLite connections are opened
separately, ID factories are unique per call, and `JobRunner.running()` runs in the
lifespan. Documentation routes are deliberately disabled on the outer app so nothing
answers without a token (`app.py:114-116`), and there are tests for that.

Security review points:

- `data_dir` is refused inside any worktree, and a pre-existing directory must be owned by
the farm uid with mode 0700 (`app.py:181-205`).
- Database files are created `0600` `O_NOFOLLOW|O_NONBLOCK`, and an existing symlink, FIFO,
  foreign owner or open mode is refused instead of followed (`app.py:209-240`).
- Output root likewise (`app.py:171-179`).
- Server-side faults never leak message or details to the client (`api/errors.py`, tested by
  9 tests covering cyclic cause chains, raising `__str__`, control-character and oversized
  messages).
- Tokens never appear in a config repr (tested).

Test quality: 67 asserts, zero fake-call assertions. Test names state the behaviour
("dangling symlink in place of the database is refused", "corrupt database fails startup and
leaves no thread").

### Correction (this review's first claim was wrong)

This review first said the branch "would revert 268ffe0". It does not. That reading came from
`git diff main..HEAD` on a branch whose base (`47b4b51`) is behind `main`; two-dot diff
lists main's own newer commits as deletions. The branch does not touch
`tests/unit/adb/test_runner.py` at all — `main` changed it. A real merge keeps main's
version: `git merge-tree --write-tree main architect/mount-api` yields a tree that still
contains the FIFO-publish fix and the `docs/reports/WP-03.md` edits. **No rebase is needed
for correctness**; rebasing only makes the PR diff readable. Recorded so the next agent does
not repeat the error: use three-dot (`main...branch`) or `merge-tree` when the base is
behind.

### Non-blocking, worth fixing in the same pass

2. The HANDOFF line says the contract request was "approved by the Integrator in the
   session". I cannot verify that from the repo, and the report itself lists what is still
   unwired — which is the honest part. The approval wording should be removed unless it is
   true, since a merged HANDOFF is read by later agents as fact.
3. `api/routes.py` previously imported `HealthResponse` from `devicefarm.app`; the branch
   moves it to `api/schemas.py`. That is the right direction (routes should not depend on the
   composition root), but it is an unowned-file edit the WP01 report should mention.
4. `artifacts/store.py`: `_enclosing_worktree` became public `enclosing_worktree` because
   `app.py` now calls it. Two real call sites, so the change is justified; it should still be
   noted as a WP10 file touched by WP01.
5. `db/connection.py`: the `try/except BaseException: close(); raise` is correct (a
   non-daemon worker thread otherwise hangs interpreter exit on a corrupt DB) and is tested.
   It is outside WP01's owned paths and should be listed in the report.

## Blockers neither branch fixes

- **There is still no way to start the service.** `ServerConfig` is only ever constructed in
  tests; there is no console script, `__main__.py`, or config loader. The API is mounted and
  green, but nothing builds it from operator input. WP09/`mount-api` should either add the
  loader or say plainly in the report that starting the service is a later WP.
- `DisplayGuard.restore`, `restore_pending`, the discovery loop and
  `LeaseService.sweep_expired` are not wired (df-arch's report says so). With no sweep,
  `/devices` stays empty and an expired lease keeps its device.

## Verdict

- `wp/08-mcp-server`: **APPROVE** — commit the report, then merge.
- `architect/mount-api`: **REQUEST CHANGES** — rebase onto `main` so `268ffe0` survives, drop
  the unverifiable "approved by the Integrator" claim, and list the three unowned-file edits
  in `docs/reports/WP-01.md`. The security reviewer should see both deltas; this review is
  not that sign-off.
