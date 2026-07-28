---
description: Stage 1 — write a plan for a goal (Fable)
argument-hint: <goal, in your own words>
allowed-tools: Bash(flow:*), Bash(git fetch:*), Read, Write, Edit, Grep, Glob
# Keep `model` in sync with plan-address.md. The model that writes the plan must be the
# same one that defends it against Sol's review — it remembers why it made each call, so
# a rejection like "we ruled that out deliberately" is grounded rather than guessed.
# If you change it, change it in both files (and fix the "(Fable)" in both descriptions).
# /flow:go reads both and will stop if they have drifted apart.
model: fable
---

Write an engineering plan for this goal:

**$ARGUMENTS**

First pick a slug: short, kebab-case, from the goal (e.g. `sse-reconnect-backoff`).
The plan lives at `.flow/plans/<slug>/plan.md` — create the directory.

Once `plan.md` is written, create the manifest. Every later stage reads it, and
pinning the base **now** is the point: the plan is written against a particular
tree, and the build must happen against that same tree.

```bash
git fetch origin
flow init "<slug>" --base origin/main
```

If this work **stacks on a branch that has not merged yet** — which is normal, since
`/flow:ship` opens a PR without merging — name the parent instead, and the base is
inherited from its branch:

```bash
flow init "<slug>" --parent "<parent-slug>"
```

Getting this wrong is not cosmetic. Branching off today's `origin/main` when the work
actually depends on an open PR is the failure that made an earlier plan carry a
hand-written warning telling its own builder to ignore the command it was following.

Before writing a line of the plan, **read the code you intend to change.** This plan
is about to be reviewed by a different model with full read-only access to this repo,
whose main job is catching places where the plan's account of the code is wrong. Every
file path, function signature, and route in the plan must be one you actually verified.

Read CLAUDE.md and follow it — especially the venv rule, simplicity discipline, and
scope discipline.

Structure the plan as:

```markdown
# <Goal>

## Problem
What's actually wrong, and how you know. Cite files.

## Approach
The chosen approach in a few sentences, and why this one.

## Alternatives rejected
What else you considered and why not. If there was no real fork, say so.

## Phase 1 — <short title>
<What this phase changes, and the file(s) it touches.>
verify: <the exact command that proves this phase works>

## Phase 2 — <short title>
...

## Risks
What could break. What you're unsure about — be honest here; the reviewer will
find it anyway, and an admitted unknown costs less than a discovered one.

## Out of scope
What you are deliberately not doing.
```

### Phases

Break the work into phases, not a flat step list. A phase is **the unit that gets
built, reviewed, tested and committed on its own** — so each one has to stand up
alone. The heading shape is load-bearing: `flow.sh` parses `## Phase <n> — <title>`
to build the manifest, and every later stage addresses work by phase number.

- Order them so each phase leaves the tree working.
- One phase per coherent change. If a phase's verify command needs a paragraph to
  explain, it is two phases.
- Most changes are 1–3 phases. Six is a sign the goal is really several goals.

Two things the manifest cannot infer from prose, so set them explicitly after `init`:

```bash
# A phase that only proves existing behaviour, or only waits on a decision from me.
# It produces no diff, so it never goes to code review.
flow phase "<slug>" 3 kind=verify      # or kind=decision

# Phases are sequential by default and the loop will NOT step over a blocked one.
# Say so when a phase genuinely does not depend on the phase before it.
flow phase "<slug>" 2 --depends-on none
flow phase "<slug>" 4 --depends-on 1,2
```

Be honest about independence. Declaring it wrongly is how a phase gets built on top
of work that was never done; leaving it sequential only costs a pause.

Rules:
- Smallest change that solves the problem. No speculative abstraction.
- Every phase needs a real verify command, invoked the way this repo invokes its
  toolchain (its pinned interpreter, package manager or task runner).
- If the goal is ambiguous or you hit a missing dependency, **stop and ask** rather
  than planning around a guess.

When the plan is written and the manifest exists, tell me the slug, the base you
pinned (and why that one), and a 3-sentence summary of the approach — not the whole
plan, I can read the file. Then tell me to run `/flow:plan-review`.
