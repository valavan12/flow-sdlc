---
description: Stage 6 — triage both code review channels, fix what's real (Opus)
argument-hint: "[phase number] [slug] — both default"
allowed-tools: Bash(flow:*), Bash(git:*), Read, Edit, Write, Grep, Glob
model: opus
---

```bash
set -- $ARGUMENTS
case "${1:-}" in
  ''|*[!0-9]*) SLUG=$(flow resolve "${1:-}"); N="" ;;
  *)           N="$1"; SLUG=$(flow resolve "${2:-}") ;;
esac
[ -n "$N" ] || N=$(flow next "$SLUG")

ROUND=$(flow round "$SLUG" "$N")
MAX=$(flow get "$SLUG" max_rounds)
SCALE=$(flow get "$SLUG" scale)
REVIEW=$(flow artifact "$SLUG" review-code "$N")
RESPONSE=$(flow artifact "$SLUG" review-code-response "$N")
```

Rounds count from 0, so the first review of a phase is `r0`.

**If `ROUND` is greater than 0, read the previous round's response first**
(`review-code-response-p$N-r$((ROUND-1)).md`). Sol has no memory between rounds — it
re-reads the whole phase each time — so every finding you rejected last round will
come back. Those arguments are decided. Do not re-open one without new evidence, and
do not accept in this round what you rejected in the last.

Read `$REVIEW` **and every `review-code-panel-*-p$N-r$ROUND.md` beside it** — the
review came from two channels, and triaging only Sol's half silently discards the
panel's. Take paths from `flow.sh artifact`, not a cwd-relative `.flow/plans/…`
— that points at a different tree inside a worktree, and the artifact name carries
the phase and round so rounds cannot overwrite each other.

Merge the channels before triaging. Group by **file**, not by `(file, line)`: the
finding contract makes `location` free text, and two models will anchor the same
defect on a definition, a call site, or the test that covers it. So merging is your
judgement, not a join — and for each merged finding, **state which channels raised
it**. A finding both Sol and a lens raised independently is the strongest signal in
the round; say so rather than letting it read like one voice.

At `light` scale, drop `nit` findings unread.

Go through **every distinct merged finding, from every channel**, one at a time. For
each: accept or reject. A panel-only finding is not a lesser finding — triaging Sol's
half and letting the rest lapse is how the second channel becomes decoration.

Before accepting a correctness finding, **reproduce it** — write the failing test, or
drive the code path and watch it break. A reviewer's confident description of a bug is
not the same as a bug. Equally, before rejecting one, go read the code and be sure.
You wrote this code; that makes you the least neutral reader of it.

Reject findings that ask for complexity this repo doesn't want, restyle working code,
or re-open decisions already made in `review-plan-response.md`.

Write your responses to `$RESPONSE`:

```markdown
# Response to code review — phase <n>, round <N>

## F1 — <title> — ACCEPTED | REJECTED
<Why. If accepted: the fix, and how you reproduced the problem first.
If rejected: the specific reason, with evidence.>
```

Fix everything you accepted. Each fix is the smallest diff that resolves the finding —
not a refactor of the surrounding module.

Then confirm the feature still works, and re-run the gates. The set may be *wider*
than the build's — the base is still the phase's baseline, so it covers the whole
phase plus whatever surface the fixes touched:

```bash
flow check "$SLUG"                  # right branch, sound base
flow gates "$SLUG" --phase "$N"
```

stdout is commands, one visible Bash call each — never `| bash`, never `eval`.
stderr carries preflights and the known-red baseline; a red gate that is in the
baseline, or that passes when its file is re-run with `-n0`, is not yours to fix
here. Report the real output, and say so explicitly if the answer is
`no gates apply`.

Commit the fixes separately from the original implementation, so the review round-trip
is legible in the history — then record the commit and close the round:

```bash
flow phase "$SLUG" "$N" --commit "$(git rev-parse HEAD)"
flow phase "$SLUG" "$N" --next-round
```

**A round is not the end.** If you accepted anything that changed behaviour, the fix
itself is unreviewed — run `/flow:code-review $N` again. The rule is mechanical, not a
judgement call: **any accepted fix touching a file outside `tests/` opens the next
round.**

Stop and escalate instead once `ROUND` reaches `MAX`. A channel that keeps finding
new blockers in the fixes for the last ones is telling you the phase needs
rethinking, not another lap. Report what is still open and let me decide — raising
the ceiling for a genuinely contentious phase is my call:
`flow set "$SLUG" max_rounds=<n>`.

Mark the phase done only when a round closes with nothing left to fix:

```bash
flow phase "$SLUG" "$N" status=done
```

Report: accepted count, rejected count, one-line reason per rejection, gate results,
and the accept rate as a number — it is the one signal that this stage is rubber-
stamping rather than judging.
