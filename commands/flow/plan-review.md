---
description: Stage 2 — Sol (gpt-5.6) and the review panel review the plan
argument-hint: [slug — defaults to the most recent plan]
allowed-tools: Bash(flow-sol:*), Bash(flow:*), Read, Write, Agent
---

Hand the plan to Sol (gpt-5.6-sol) for adversarial review.

Resolve the slug — pass `$ARGUMENTS` through if given, otherwise let it default:

```bash
SLUG=$(flow resolve "$ARGUMENTS")
```

Then run this Bash call with `run_in_background: true` — the panel below is meant to
run *while* Sol does, and Sol reads the repo before it answers, so a foreground call
blocks for several minutes:

```bash
flow-sol plan "$(flow artifact "$SLUG" plan)" \
                    "$(flow artifact "$SLUG" review-plan)"
```

Sol runs read-only and cannot touch the tree.

## Second channel — the panel

While Sol runs, spawn the panel concurrently. It supplements Sol; it does not
replace it. Sol's whole value is being a non-Claude model, and a panel of Claude
lenses is a different check, not a better one.

At `light` scale, skip the panel on plans entirely. At `standard`, run
`flow-codebase-truth` and `flow-conventions`. At `full`, add `flow-test-quality`.

```bash
SCALE=$(flow get "$SLUG" scale)
```

Spawn one subagent per lens with `subagent_type` set to the lens name and tell it
which plan file to review. Each has `Read, Grep, Glob` and no `Bash` — read-only by
tool restriction rather than by instruction, which also means it **cannot write its
own artifact**. Each returns its whole review as text; you persist it with `Write` —
once per lens, with `LENS` set to the lens name **without its `flow-` prefix**, so
the filename matches what `plan-address.md` globs for:

```bash
LENS=codebase-truth      # codebase-truth | conventions | test-quality
flow artifact "$SLUG" review-plan-panel "" "$LENS"
```

The `flow-` prefix belongs to `subagent_type`, not to the artifact name. Writing
`<lens>` inside the fence instead of a variable makes the line unrunnable — bash
parses it as input redirection and never reaches `flow.sh`.

A plan review needs no diff — the plan file and the tree are both readable.

If a lens comes back `Agent type 'flow-…' not found`, the registry has not picked up
`.claude/agents/` — Claude Code watches only directories that existed at session
start. **Restart the session.** Do not quietly substitute a `general-purpose` agent;
say that the panel did not run.

## Report

Read Sol's file and each lens's file, then report:
- each channel's verdict line, named
- the total finding count by severity across channels
- the blockers and majors only, one line each, tagged with the channel
- any finding **more than one channel raised** — that agreement is the strongest
  signal you have before triage

Do not start fixing anything and do not argue with the review yet — that's the next
stage. Just tell me it's ready for `/flow:plan-address`.
