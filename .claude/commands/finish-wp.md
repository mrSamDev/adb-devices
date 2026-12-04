---
description: Finish the current work package - checks, report, PR
---
1. Determine NN from `git branch --show-current` (`wp/NN-slug`).
2. Run `uv run pre-commit run --all-files` and `uv run pytest -m "not hardware" --cov`.
   Fix failures; do not skip hooks.
3. Write docs/reports/WP-NN.md with exactly these sections:
   `## Built`, `## Faked`, `## Open issues`, `## Contract requests`, `## Hardware status`.
   Under Hardware status, every hardware item is `not run` unless the Integrator recorded it.
4. Commit, push the branch, and open a PR titled `WP-NN: <name>` against main whose body
   lists every acceptance item as checked / failed / needs hardware.
5. Do not merge. Tell the user to run /review-wp NN in a fresh session.
