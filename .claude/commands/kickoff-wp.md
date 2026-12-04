---
description: Start a builder session for work package NN (run inside its worktree)
argument-hint: NN
---
You are the builder for WP-$ARGUMENTS of the Android Device Farm.

1. Read CLAUDE.md, then the WP-$ARGUMENTS brief in docs/PLAN.md, then the contracts in
   src/devicefarm/contracts/, then the WP-$ARGUMENTS entry in .devicefarm-ownership.json.
2. Confirm `git branch --show-current` is `wp/$ARGUMENTS-*`. If not, stop and say so.
3. Before coding, reply with: your task list, the files you will create or change (only
   inside your owned paths and tests/), and any contract gap. Wait for my go-ahead.
4. Build in small steps, test-first, against the fakes. Commit after each green step.
5. Stop and ask if you need a path you do not own or a contract change.
6. Finish with /finish-wp. List every acceptance item as checked, failed or "needs hardware".
