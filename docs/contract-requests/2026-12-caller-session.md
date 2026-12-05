# Contract request: the `CallerSession` authorisation seam

Status: open, for the Integrator. Raised after the WP11 security review (PR #13,
`docs/reports/WP-11.md` → "Security review").

## What

Decide where the authorisation seam for WP11's three navigation tools lives, so that it has
one owner, one implementation, and one test that proves the real `SessionGate` backs it.

Today `src/devicefarm/navigation/tools.py:37` declares:

```python
class CallerSession(Protocol):
    async def navigation_session(
        self, caller: str, session_id: SessionId
    ) -> NavigationSession: ...
```

## Why

The review's high finding: **this protocol has zero implementations and zero consumers.**

```
$ grep -rn "navigation_session\|NavigationServices" src/ | grep -v 'navigation/'
(no output)
```

`serve_stdio` (`src/devicefarm/mcp/server.py:111`) never passes `extra_registrar`, so
`create_mcp_server` is only ever given a registrar in tests. Nothing constructs
`NavigationServices`. The consequence is not a live exploit — the tools are unreachable in
production — but the seam *is* the control:

- A `Protocol` with one method is satisfied by anything with that name. An adapter written as
  `return self._navigation[caller]` (reusing a cached `NavigationSession`) type-checks, passes
  the whole suite, and silently drops ownership, lease liveness, install state and audit.
- The reviewer demonstrated this: replacing `navigation_session(services.caller, session_id)`
  with a hardcoded `SessionId("sess-alice")` reddens **only two tests**, both WP11's own
  against WP11's own fake (`OwnedSessions`, `tests/integration/test_navigation_tools.py:43`).
  Nothing in `mcp/` notices, because nothing in `mcp/` calls these tools.
- Two further findings are downstream of the same gap and cannot be fixed in WP11:
  - **M2:** replayed input has no foreground check and no device lock. `ui.*` obtains both
    through `gate.open`, which requires `holding_device_locks`. `navigation_session` returns a
    session with no lock scope, so a backgrounded app would receive saved taps and typed text.
  - **M3:** no audit row per navigation tool. The protocol passes the session but **no action
    name**, so an adapter cannot distinguish `ui.save_path` from `ui.run_path`, and the trail
    cannot answer "who replayed path X on which build".

## Proposed shape

Option A — **delete the protocol; `mcp/` owns the adapter** (reviewer's preference):

```python
# src/devicefarm/mcp/navigation.py, owned by WP08
def navigation_services(services: McpServices, gate: SessionGate) -> NavigationServices:
    """Build WP11's services over the farm's own session gate."""


# navigation/tools.py shrinks to the three tool bodies plus NavigationServices,
# taking CallerSession out of the Protocol list entirely.
```

The adapter implements `navigation_session` by calling the real gate, forwarding a per-tool
action name and holding the device lock:

```python
async def navigation_session(
    self, caller: str, session_id: SessionId, action: str
) -> NavigationSession:
    session = await self._gate.open(session_id, action)  # ownership, lease, audit, lock
    app = self._gate.installed(session)                  # install state
    ...
```

`register_navigation_tools` is then passed to `create_mcp_server(..., extra_registrar=...)`
in `serve_stdio` and in the composition root.

Option B — **the seam moves into `contracts/`** as a `Protocol` with the action parameter, if
the Integrator wants it available to WP12/15/16's adapters too. This costs a `contracts/`
change and a `ContractVersion` bump; it is the right call only if more than one adapter will
implement it.

Either way the same three things must land **in one commit**, or the boundary is unchecked
again:

1. the adapter,
2. the `serve_stdio` / composition-root wiring,
3. a test that registers the tools through `create_mcp_server(..., extra_registrar=...)` and
   asserts a **foreign** session is refused with `SessionNotFoundError` — through the real
   `SessionGate`, not a double.

## Impact

| WP | Effect |
| --- | --- |
| WP11 | Loses `CallerSession` (option A) or gains a signature change (option B). Tools become reachable. |
| WP08 | Owns the adapter and the wiring; gains the `action` argument on the seam. |
| WP09 | None. The REST routes use `api/sessions.py`'s own check. |
| WP12/15/16 | Reuse the adapter shape for framework-specific navigation, if they add any. |

## Not requested here

- `SavedPathRepository` and `ScreenBounds` stay in `navigation/tools.py`. They carry no
  authorisation duty; the reviewer agreed they are fine where they are.
- M4 (a refused saved path echoing its values) is already fixed in #13.
