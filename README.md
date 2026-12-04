# Android Device Farm

Agent-native Android device farm. See [docs/PLAN.md](docs/PLAN.md) for the build plan and
[CLAUDE.md](CLAUDE.md) for the rules every agent follows.

```bash
uv sync --all-groups
uv run pre-commit install --install-hooks
tools/new_wp_worktree.sh 03     # worktree + branch for a work package
```
