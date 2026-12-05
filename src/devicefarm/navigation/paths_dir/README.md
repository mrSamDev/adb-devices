# Saved navigation paths

`navigation.paths_dir` in `devicefarm.yaml` points at this directory. Each `*.yaml` file here
is one `SavedPath` document, the same document that `ui.save_path` writes to the `nav_paths`
table, so a path can be kept in the repo and imported.

The file is data, never instructions. It is parsed by `devicefarm.navigation.paths.SavedPath`:
unknown fields and unknown step kinds are refused, the step count and every string are
bounded, and no field can carry a shell or adb command.

```yaml
version: 1
name: login            # lowercase slug, unique per package_id
package_id: org.example.app
steps:
  - kind: route
    route: login
  - kind: wait
    target: { text: "Welcome back" }
    max_attempts: 3
  - kind: tap
    target: { test_id: login_button }
  - kind: enter_text
    text: agent@example.test
  - kind: swipe
    start: { x: 540, y: 1800 }
    end: { x: 540, y: 600 }
    duration_ms: 300
  - kind: back
```

| kind | fields |
| --- | --- |
| `route` | `route` (1-200 chars) |
| `tap` | `target`: a selector (`test_id`, `text`, `desc`, `bounds`) or a `{x, y}` point |
| `enter_text` | `text` (≤ 200 printable ASCII chars, no `%`) |
| `swipe` | `start`, `end`, `duration_ms` (1-10000) |
| `back` | none |
| `wait` | `target`, `max_attempts` (1-10) |

A file larger than 64 000 bytes is refused before it is parsed.
