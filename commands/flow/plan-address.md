---
description: Stage 3 — triage both plan review channels, update the plan (Fable)
argument-hint: [slug — defaults to the most recent plan]
allowed-tools: Bash(flow:*), Read, Edit, Write, Grep, Glob
# Keep `model` in sync with plan.md — see the note there for why. If you change it,
# change it in both files. /flow:go reads both and will stop if they have drifted apart.
model: fable
---

Resolve the slug — pass `$ARGUMENTS` through if given, otherwise let it default:

```bash
SLUG=$(flow resolve "$ARGUMENTS")
```

Read the plan and **both review channels** — Sol's file, and every
`review-plan-panel-*.md` beside it. Triaging only Sol's half silently discards the
panel's.

```bash
flow artifact "$SLUG" plan
flow artifact "$SLUG" review-plan
RESPONSE=$(flow artifact "$SLUG" review-plan-response)
```

Merge by **file**, not by `(file, line)` — `location` is free text and two models
anchor the same defect differently, so merging is judgement rather than a join. For
each merged finding, state which channels raised it: independent agreement between
Sol and a lens is the strongest signal in the round.

Go through **every distinct merged finding, from every channel**, one at a time. For
each, decide: accept or reject. A panel-only finding is not a lesser finding —
triaging Sol's half and letting the rest lapse is how the second channel becomes
decoration.

You are not required to agree. Sol reviewed the plan without the context of our
conversation and without knowing what we deliberately ruled out — it will sometimes be
wrong, and it will sometimes ask for complexity this repo doesn't want. A reviewer
being confident is not evidence. But do not reject a finding because it's inconvenient:
if Sol caught a wrong assumption about the code, **go read the code and confirm who's
right** before you write a word of rebuttal.

Write your responses to `$RESPONSE`:

```markdown
# Response to plan review

## F1 — <title> — ACCEPTED | REJECTED
<Why. If accepted: what changed in the plan. If rejected: the specific reason,
with evidence — a file you read, a convention in CLAUDE.md, a scope decision we made.>
```

Then edit `plan.md` to fold in everything you accepted. Use Edit, not Write —
surgical changes only.

If you changed the phases at all — added, split, removed or renumbered one — the
manifest is now stale, because it was parsed from `plan.md` before this stage ran.
Every later stage addresses work by phase number, so re-sync it:

```bash
flow resync "$SLUG"
```

It merges rather than replaces: surviving phases keep their status, round, commits
and baseline; new ones arrive as `todo`. It refuses if a phase that already has
commits has disappeared from the plan — that means reviewed work would be orphaned,
which is mine to reconcile, not yours.

If a finding reveals the whole approach is wrong, say so plainly and stop. Replanning
is cheaper now than after the code exists.

Report to me: accepted count, rejected count, whether the approach survived, the
one-line reason for each rejection, and the phase list after resync. Then tell me to
run `/flow:build`.
