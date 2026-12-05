# Contract request: record how a build relates to its `commit_sha`

Status: open, for the Integrator. Raised while answering "should the caller upload the APK
instead?" (`docs/reports/HARDWARE-SMOKE.md` is the hardware run that started it).

## What

Add to `BuildManifest` a field stating whether the APK was **produced from** the recorded
`commit_sha` or merely **found at** a caller-named path, and a field naming the commit the
worktree was actually at when the build ran. Proposed:

```python
class BuildProvenance(enum.StrEnum):
    BUILT = "built"  # a build tool ran against the worktree
    SUBMITTED = "submitted"  # an APK the caller handed over was copied and registered


class BuildManifest(_Contract):
    ...
    provenance: BuildProvenance
    source_commit_sha: CommitSha | None  # the worktree's actual HEAD, when one was read
```

`BuildManifest` is frozen (`contracts/`), so this is not an edit a builder can make.

## Why

`commit_sha` is self-reported today. Nothing reads the worktree's HEAD or checks it is
clean, for any provider:

```
$ grep -rn "commit_sha" src/devicefarm/build/*.py
src/devicefarm/build/providers.py:195:        commit_sha=request.commit_sha,

$ grep -rn "git\b\|rev-parse\|HEAD" src/devicefarm/build/providers.py
(no output)
```

`_manifest` copies `request.commit_sha` straight into the manifest
(`providers.py:195`). `AndroidNativeProvider.build` mounts `worktree` read-only at `/src`
and runs `build-apk` on it (`providers.py:294-295`), so the APK reflects **whatever the
worktree contained**, which the caller controls and the farm does not check.

The farm's stated differentiator is evidence tied to an exact build and commit
(`docs/PLAN.md`, "Summary" and "Kept from the original plan": *"Immutable APKs and
evidence, each tied to a build ID and commit SHA"*). As built, that tie is a claim the
caller made, not an observation the farm made.

This is not an exploit — the farm's own callers are trusted, and the worktree root is
operator-configured. It matters because:

- **`evidence.compare`** and any before/after flow compare two builds. If `commit_sha` is
  unverified, a "before/after" can silently compare two builds of the same tree, or of a
  tree at neither recorded commit, and report a difference or a pass that means nothing.
- **A future caller-supplied APK path is undetectable.** `PrebuiltProvider` already copies
  an APK from a caller-named `project_file` inside the worktree
  (`providers.py:229-237`). Once the manifest records a `provenance`, a `SUBMITTED` build
  can be refused by `evidence.compare` against a `BUILT` one, or labelled in output. Without
  the field there is nothing to refuse on.
- `framework` already distinguishes `prebuilt` from `android-native`, so the *provider* is
  known. What is unknown is whether the bytes correspond to the commit, which `framework`
  cannot express: a `prebuilt` APK could be stale, and an `android-native` build could come
  from a dirty tree.

## Options, cheapest first

1. **Provenance only (smallest).** `BuildProvenance` set by each provider (`BUILT` for a
   provider that ran a build tool, `SUBMITTED` for `prebuilt`). No git access. Records the
   weaker fact honestly and gives downstream code something to switch on.
2. **Read the worktree HEAD (still small).** Before building, run `git -C worktree
   rev-parse HEAD` and `git status --porcelain` through the existing argv-only runner, and
   record `source_commit_sha` plus a dirty flag. Fail or refuse when it disagrees with
   `commit_sha`. This is the one that closes the gap; option 1 only labels it.
3. **Verify after the fact.** Keep the build unconstrained and compare the recorded commit
   against the APK's contents. Not possible in general: nothing in an APK identifies a
   commit.

Option 2 is what makes the manifest mean what `docs/PLAN.md` says it means. Option 1 is
still worth having on its own, because a caller-supplied APK is otherwise indistinguishable
from a built one, and that is the case being considered next.

## Not requested here

- Uploading an APK over HTTP (`POST /artifacts` plus a `submitted_apk_id` on a build). That
  would need its own request: size limits, content addressing, who may submit, and whether
  an upload may ever be installed without a `BUILD_ID` behind it.
- Replacing `worktree: Path` in `BuildSubmitRequest` with a repository identifier the farm
  resolves. Same seam, separate change.

## Evidence this survives a review

Both claims above are one command each (`grep` output quoted verbatim). The hardware smoke
run reached `install` and `launch` on a real SM-M325F using `Framework.PREBUILT` with a
locally built APK, so the self-reported path is the one that currently works end to end.
