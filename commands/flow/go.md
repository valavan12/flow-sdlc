---
description: Stages 1-3 in one shot — plan, Sol reviews it, address the review. Stops before any code is written.
argument-hint: <goal, in your own words>
---

Run the plan loop end to end for this goal, then stop:

**$ARGUMENTS**

You are orchestrating. Do not write the plan yourself and do not review it yourself —
the whole point is that different models do each stage. Your job is to run the three
stages in order, stop early if a stage says stop, and report.

## Preflight

Read the `model:` frontmatter of both `.claude/commands/flow/plan.md` and
`.claude/commands/flow/plan-address.md`. They must be the same model: the plan's author
is the one who defends it against Sol's review.

If they differ, **stop before Stage 1** and tell me both values. Do not pick one and
carry on. A mismatch means someone edited one file and not the other, and the fix is a
one-line edit — but it is mine to make, because I may have meant it.

## Stage 1 — plan (Fable)

Read the `model:` field from the frontmatter of `.claude/commands/flow/plan.md` and use
that as the subagent's model — do not assume a value. That frontmatter is the single
source of truth for who plans, so changing it there changes both this command and the
manual `/flow:plan` path together.

Spawn a subagent with that model, `subagent_type: general-purpose`, and this prompt:

> Read `.claude/commands/flow/plan.md` and follow its instructions exactly, for this
> goal: **$ARGUMENTS**
>
> Two deviations, because you are running unattended:
> - You cannot ask the user anything. If the goal is ambiguous, or you hit a missing
>   dependency, or you would have to guess at a decision that is the user's to make —
>   do **not** guess. Return exactly `BLOCKED: <what you need and why>` and write no plan.
> - Ignore its closing instruction about which command to run next.
>
> Return `SLUG: <slug>` on the first line, `BASE: <base_symbolic> — <why>` on the
> second, then a 3-sentence summary of the approach.

If it returns `BLOCKED:`, stop. Report the blocker to me verbatim and do not continue —
a plan built on a guess is worse than no plan.

Surface the `BASE:` line in your report. Branching off today's `origin/main` when the
work actually stacks on an open PR is the failure this loop has hit twice, and it is
invisible until the build produces a diff against code that was never there.

## Stage 2 — plan review (Sol)

Take `SLUG` from Stage 1's `SLUG:` line, then run with `timeout: 600000` — Sol reads
the repo before answering and takes ~6 minutes:

```bash
SLUG=<the slug Stage 1 returned>
flow sol plan "$(flow artifact "$SLUG" plan)" \
                    "$(flow artifact "$SLUG" review-plan)"
```

Take both paths from `flow.sh`, not a cwd-relative `.flow/plans/…`: that tree is
gitignored, so inside a worktree the relative form points somewhere else entirely.

If this exits non-zero, stop and show me the error. Do not fall back to reviewing the
plan yourself — a Claude model reviewing a Claude plan is not the check I asked for.

While Sol runs, spawn the **panel** concurrently, exactly as
`.claude/commands/flow/plan-review.md` specifies: lenses chosen by scale, one
subagent each with `subagent_type` set to the lens name, each **returning its review
as text that you persist yourself** with `Write`, to the path `flow.sh artifact`
gives you — `artifact` only prints a path, it writes nothing. The lenses have
`Read, Grep, Glob` and no `Bash` or `Write`, so a lens cannot write its own file.
Read that file rather than re-deriving the rules here — there should be one
plan-review implementation, and this stage inlining its own is how the two drift
apart.

The panel supplements Sol. It never substitutes for it: if Sol failed, the check you
were asked for did not happen, whatever the lenses say.

## Stage 3 — address the review (Fable)

Read the `model:` field from the frontmatter of `.claude/commands/flow/plan-address.md`
and use that as the subagent's model — again, do not assume a value.

Spawn a subagent with that model, `subagent_type: general-purpose`, and this prompt:

> Read `.claude/commands/flow/plan-address.md` and follow its instructions exactly, for
> slug `<slug>`. Ignore its closing instruction about which command to run next.
>
> Return: accepted count, rejected count, whether the approach survived, and one line
> per rejection with its reason.

## Report

Then stop — do not run `/flow:build`. Tell me:
- the phase list the manifest ended up with — number, title and kind — since that is
  what `/flow:build` will iterate, and Stage 3 may have changed it
- each channel's verdict line — Sol's and each lens's, named — and the finding count
  by severity across all of them, plus anything more than one channel raised
- what Fable accepted, and what it rejected with the one-line reason for each
- whether the approach survived
- the paths to `plan.md`, every review file — Sol's and each lens's — and the
  response, so I can read them

If Fable rejected a blocker or major finding, say so prominently. That is the one place
this loop can quietly go wrong: Fable is marking its own homework, and a rejected
blocker is the thing most worth my attention before code gets written.
