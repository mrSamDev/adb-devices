# Contract request: `Framework.IOS_SIMULATOR`

Status: applied on `architect/ios-simulator`, for the Integrator to review. From
`docs/iOS simulator support.plan.md`, step 2.

## What

Add one member to `Framework` in `contracts/states.py`:

```python
IOS_SIMULATOR = "ios-simulator"
```

## Why

An app selects the iOS simulator platform with `app.framework: ios-simulator` in its
`devicefarm.yaml`, and the build manifest records the same value. No existing member
describes a simulator `.app`.

## Impact

| Area | Effect |
| --- | --- |
| Database | Migration V4 rebuilds `builds`, whose `framework` CHECK lists the members. |
| REST | `tests/fixtures/api/openapi.json` regenerated; the enum gains `ios-simulator`. |
| Build, adapter, wiring | Plan steps 4, 5 and 7 choose implementations by this member. |

## Not requested here

- Hyphens in `PackageId` (plan, "Decisions for the Integrator", item 2).
