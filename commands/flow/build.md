---
description: Stage 4 — implement the reviewed plan (Opus)
argument-hint: "[phase number] [slug] — both default"
allowed-tools: Bash(flow:*), Bash(git:*), Read, Edit, Write, Grep, Glob
model: opus
---

`$ARGUMENTS` is `[<n>] [<slug>]`, both optional and either order-independent by
shape. Bare `/flow:build` means "the next actionable phase of the current slug",
which is the normal case.

```bash
set -- $ARGUMENTS
case "${1:-}" in
  ''|*[!0-9]*) SLUG=$(flow resolve "${1:-}"); N="" ;;
  *)           N="$1"; SLUG=$(flow resolve "${2:-}") ;;
esac
[ -n "$N" ] || N=$(flow next "$SLUG")   # refuses if everything is blocked
```

The first argument is read as a phase number only when it *is* one. `/flow:build
my-slug` still means the slug — otherwise it would be taken as a phase number while
some unrelated slug got resolved, and the branch switch would happen before anything
noticed.

`next` returns the first phase that is neither done nor blocked and whose
`depends_on` are satisfied. Phases are sequential by default, so it will not step
over a blocked prerequisite. If it refuses, it prints what each blocked phase is
waiting on — those are decisions, not obstacles. Report them and stop.

## Route on the phase's kind

```bash
KIND=$(flow phase "$SLUG" "$N" | jq -r .kind)
```

- **`decision`** — the phase exists to get an answer from me, not to write code.
  Record the question and stop: `flow phase "$SLUG" "$N" --blocked-on "<the question>"`.
- **`verify`** — the behaviour already exists and the phase proves it. Run the
  phase's verify command and report the real output, then **check that claim**:

  ```bash
  [ -z "$(git status --porcelain)" ] || echo "NOT a verify phase after all"
  ```

  Clean tree: mark `status=done` and skip `/flow:code-review` — there is nothing to
  review. Dirty tree: proving the behaviour needed a fix, which happens often. The
  planner typed this phase before anyone knew that. **Fall through to the `build`
  path below** — gates and review — rather than closing it. Closing a dirty verify
  phase ships an edit with no gates and no review, and the next phase's baseline is
  stamped past it, so nothing downstream sees it either.
- **`build`** — the ordinary path below.

Read the plan that survived review, plus the response file so you know which findings
were rejected and why. Do not re-litigate those; they were decided.

```bash
flow artifact "$SLUG" plan
flow artifact "$SLUG" review-plan-response
```

Always take paths from `flow.sh`, never a cwd-relative `.flow/plans/…` — that
tree is gitignored, so inside a worktree the relative path points at a different and
nearly empty directory.

Branch off the base the plan was written against — **not** `origin/main`. The
manifest pinned it at plan time, and for stacked work it is a parent branch that
`origin/main` does not contain:

```bash
BASE=$(flow base "$SLUG")
BRANCH=$(flow get "$SLUG" branch)
git fetch origin

# Switching with a dirty tree drags the changes onto the target branch silently.
[ -z "$(git status --porcelain)" ] || { echo "working tree is dirty"; exit 1; }

if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
  git switch "$BRANCH" || exit 1     # fails if another worktree holds it
  flow check "$SLUG"      # right branch, and base still an ancestor
else
  git switch -c "$BRANCH" "$BASE"
fi
```

**If any of those three fail, stop and tell me — do not work around them.**

- A dirty tree is someone else's uncommitted work. `git switch` carries it onto
  this branch without complaint, and the gates then run against a mixed tree.
- A failed `switch` usually means the branch is checked out in another worktree.
  This repo runs ~15 of them; that is a missing precondition, not an obstacle.
- `check` refuses rather than warns. It fails either because HEAD is on the wrong
  branch, or because the base was orphaned — usually by a parent squash-merging —
  in which case every later diff would drag in work that is not this branch's.
  Choosing the replacement base is a judgement call, so it asks rather than guesses.

## Build phase N — and only phase N

```bash
BEFORE=$(git rev-parse HEAD)
flow phase "$SLUG" "$N" status=building
```

That transition refuses a blocked phase or one whose `depends_on` are unmet, and it
stamps the review baseline at the current HEAD. The stamp is what makes out-of-order
work safe: build 1, build 3, then resume 2, and phase 2's review still reads phase 2
rather than swallowing phase 3.

Implement **only** the `## Phase $N` section of the plan. Not the phases after it,
however small they look: each phase is reviewed and tested on its own, and work that
leaks forward arrives in the next phase's diff having already been reviewed as part
of this one — or worse, never reviewed at all.

Run that phase's verify command, using whatever interpreter or task runner this
repo pins — `flow gates` prints the repo's own toolchain, so follow it rather than
reaching for a system `python`/`npm`.

Follow the repo's `CLAUDE.md` if it has one: smallest diff that satisfies the phase,
no speculative abstraction, its commit-message convention.

If reality diverges from the plan — a signature is different, a phase turns out
impossible — **stop and tell me**. Do not silently redesign. The plan was reviewed;
a quiet deviation is unreviewed work. If the phase is blocked on a decision that is
mine, record it and stop rather than guessing:

```bash
flow phase "$SLUG" "$N" --blocked-on "<the question, in one sentence>"
```


## Gates — before you commit

Drive the actual feature first — don't just assert it compiles. Then:

```bash
flow gates "$SLUG" --phase "$N"
```

**stdout is gate commands and nothing else. Run each as its own visible Bash call —
never `| bash`, never `eval`.** Piping them past the guard that enforces the venv
rule defeats the point of having one, and hides which gate failed.

**stderr carries preflight notes and known-red gates.** A preflight means a missing
or lock-drifted toolchain — an absent virtualenv, absent `node_modules`. Apply the
repo's own install step (the lock-pinned, idempotent one) and re-run `gates`.

**When a gate goes red, do not assume it is yours.** Check it against the
`# BASELINE:` lines on stderr, and re-run a failing test file serially before
believing it — parallel runners surface order-dependent flakes that are not yours.
If it reproduces serially and is not in the baseline, it is this phase's and blocks the
handoff. If it is pre-existing, say so explicitly and **do not fix it here** — that
is a different phase.

If it prints `no gates apply for this diff`, say so explicitly. Silence reads as
"gates passed", and this loop has already been burned by a green run that never ran.

Report the real output.

## Commit — only once the gates are green

Reviews are scoped from the recorded commit, so an unrecorded one makes the next
review re-read this phase. Record **only if the phase actually committed**: a
borrowed sha would make a commit-less phase look reviewable and seat a later
baseline on the wrong commit.

```bash
git commit ...
if [ "$(git rev-parse HEAD)" = "$BEFORE" ]; then
  flow phase "$SLUG" "$N" status=done      # nothing was written
else
  flow phase "$SLUG" "$N" status=review --commit "$(git rev-parse HEAD)"
fi
```

Gates run before this, not after — a red gate should never land on a phase already
marked reviewable.

Then tell me it's ready for `/flow:code-review $N`.

**Before the PR**, run the branch-wide set once — `flow gates "$SLUG"`
with no `--phase`. Per-phase runs only ever gate the surface that phase touched, so
a later phase can regress an earlier one's surface without those gates re-running.
Nothing else owns that run.
