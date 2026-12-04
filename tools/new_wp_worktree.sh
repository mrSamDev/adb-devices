#!/usr/bin/env bash
# Create a worktree + branch for a work package and install hooks in it.
# Usage: tools/new_wp_worktree.sh 03
set -euo pipefail

nn="${1:?usage: $0 NN}"
root="$(git rev-parse --show-toplevel)"
slug="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["wps"][sys.argv[2]]["name"])' \
  "$root/.devicefarm-ownership.json" "$nn")"
dir="$root/../df-wp$nn"

git -C "$root" worktree add "$dir" -b "wp/$nn-$slug" main
cd "$dir"
uv sync --all-groups
uv run pre-commit install --install-hooks
echo "Ready: cd $dir && claude   then run: /kickoff-wp $nn"
