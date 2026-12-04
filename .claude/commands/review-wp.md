---
description: Review the PR for work package NN with fresh-context reviewer agents
argument-hint: NN
---
Use the `reviewer` subagent to review WP-$ARGUMENTS on the current branch against
docs/PLAN.md and CLAUDE.md (diff: `git diff main...HEAD`).

If the diff touches subprocess, ADB arguments, paths, auth, Docker builds, artifacts or
redaction, also run the `security-reviewer` subagent in parallel.

Report both verdicts and the combined findings list with file:line. Do not edit code.
