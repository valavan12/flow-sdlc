---
description: Stage 5 — Sol (gpt-5.6) and the review panel review the code
argument-hint: "[phase number] [slug] — both default"
allowed-tools: Bash(flow-sol:*), Bash(flow:*), Bash(git status:*), Bash(git log:*), Bash(git diff:*), Read, Write, Agent
---

Hand one phase's diff to Sol (gpt-5.6-sol) for adversarial review.

```bash
set -- $ARGUMENTS
case "${1:-}" in
  ''|*[!0-9]*) SLUG=$(flow resolve "${1:-}"); N="" ;;
  *)           N="$1"; SLUG=$(flow resolve "${2:-}") ;;
esac
[ -n "$N" ] || N=$(flow next "$SLUG")
```

First check `git status` — if there's uncommitted work, tell me before reviewing.
Sol reviews commits against the base, so uncommitted changes are invisible to it.

Then run this Bash call with `run_in_background: true` — the panel below is meant to
run *while* Sol does, and a foreground call blocks for its whole ~6 minutes:

```bash
flow check "$SLUG"                       # asserts the branch and the base
BASE=$(flow base "$SLUG" --phase "$N")   # the phase before this one
OUT=$(flow artifact "$SLUG" review-code "$N")
flow-sol code "$BASE" "$OUT"
```

Scope the review to **this phase**, not the whole branch. `base --phase` returns the
last commit of the previous phase that produced any, so phase 4's review reads phase
4 — not phases 1–3 again, whose findings were already triaged and would cost another
~6 minutes to re-derive.

Ask the **manifest** whether there is anything to review, not the range:

```bash
COMMITS=$(flow phase "$SLUG" "$N" | jq '.commits | length')
```

- `COMMITS` is 0 — the phase genuinely produced nothing (a verify- or decision-kind
  phase). Close it and move on; otherwise `next` returns it forever and the loop
  cannot advance:
  `flow phase "$SLUG" "$N" status=done`
- `COMMITS` is non-zero but `git log "$BASE"..HEAD` is empty — the base is wrong, not
  the phase. **Stop and tell me.** These two look identical from the range alone, and
  treating the second as "nothing to review" silently loses a review.

Take the output path from `flow.sh artifact`, never a cwd-relative
`.flow/plans/…`. That directory is gitignored, so inside a worktree the
relative path resolves to a *different, nearly empty* tree — the review would land
where no other stage will look for it. `artifact` also carries the phase and round
into the filename, so round 2 of phase 3 cannot overwrite round 1 of phase 1.

Review against the manifest's base, **never** a hardcoded `main`. On stacked work
`main` contains neither the parent's commits nor this branch's, so the diff would
be wrong in both directions.

`check` refuses for two reasons: `HEAD` is not the manifest's branch, or the pinned
base is no longer an ancestor of `HEAD` — usually because the parent squash-merged.
It does **not** hand you a fix for the second case, deliberately: the obvious
candidate (`git merge-base HEAD <base_symbolic>`) is the pre-parent fork point, and
using it silences the check while leaving the parent's work inside the diff.
Choosing the replacement base changes what the review is scoped to, so stop and
tell me rather than picking one.

Sol runs read-only against that diff and cannot touch the tree.

## Second channel — the panel

While Sol runs, spawn the panel. These are **codebase-grounded specialists**, and
they supplement Sol rather than replacing it: Sol's value is that it is not a Claude
model, and nothing here changes that.

Pick the lenses by scale and by what the diff touches:

```bash
SCALE=$(flow get "$SLUG" scale)
```

| lens | when |
|---|---|
| `flow-codebase-truth` | always |
| `flow-conventions` | `standard` and `full` |
| `flow-test-quality` | at `full`, or at `standard` when the diff touches `tests/` |

`light` means exactly one lens — the `tests/` trigger is gated on scale so it cannot
quietly make it two.

The lenses have `Read, Grep, Glob` and **no `Bash`** — read-only by tool
restriction, not by asking nicely. Sol gets that guarantee from a sandbox (`sol.sh`
pins `sandbox_mode="read-only"`); a Claude subagent has no equivalent, so the
restriction has to be the tool list.

That means **they cannot run `git diff` — you must hand them the diff**. Write it
somewhere they can read first:

```bash
DIFF=$(flow artifact "$SLUG" diff "$N")
git diff "$BASE"...HEAD > "$DIFF"
git diff --name-only "$BASE"...HEAD          # the changed-file list, for the prompt
```

Spawn them **concurrently**, one subagent each, with `subagent_type` set to the lens
name. Give each: the phase under review, the path to `$DIFF`, the changed-file list,
and the instruction to read the real files in the tree — the diff is the change, the
tree is the truth.

Each lens **returns its whole review as text**; it cannot write. Persist each one
yourself with `Write`, once per lens, with `LENS` set to the lens name **without its
`flow-` prefix** — that prefix belongs to `subagent_type`, not to the artifact name,
and `code-address.md` globs for the unprefixed form.

The `Write` grant above is unscoped, unlike every `Bash(…)` beside it: this harness
has no path-scoped write grant to give it. So "writes only its own artifact" is
enforced by this instruction, not by the tool list — the opposite of the lenses,
whose read-only-ness is mechanical. Write nothing but the paths below.

```bash
LENS=codebase-truth      # codebase-truth | conventions | test-quality
flow artifact "$SLUG" review-code-panel "$N" "$LENS"
```

Use a variable, not a literal `<lens>`: inside a bash fence that is input
redirection, so the line dies before `flow.sh` runs.

That split is the point. A reviewer that can write is a reviewer that can edit the
tree it is reviewing — which happened during this project, and cost a round of work.

If a lens comes back `Agent type 'flow-…' not found`, the agent registry has not
picked up `.claude/agents/` — Claude Code only watches directories that existed when
the session started. **Restart the session**; the definitions are fine. Do not
silently fall back to a `general-purpose` agent without saying so: the lens prompt
is the whole point, and an unlabelled substitute makes the panel look like it ran.

## Report

When everything has finished, read Sol's file and each lens's file, and report:
- each channel's verdict line, named
- the total finding count by severity, across channels
- the blockers and majors only, one line each, tagged with which channel raised them
- which findings **more than one channel raised** — cross-channel agreement is the
  strongest signal available here, and it is worth naming before triage starts

Don't fix anything yet — that's `/flow:code-address`.
