# Phase 6 — the unbuilt half

Phases 1–5 shipped: the manifest CLI, per-phase base refs, phased build, gates, and
the three-lens review panel. **Phase 6 is not started.** It is the speculative half —
phases 1–5 each closed a defect with evidence on disk, phase 6 is designed from
reasoning rather than from something that went wrong.

That is deliberate and worth preserving: *using the loop on real work will produce
better requirements for phase 6 than reasoning about it will.* If you are picking
this up cold and have not yet run `/flow` on a real task, do that first.

---

## What is missing

| # | stage | status |
|---|---|---|
| 1–3 | `plan`, `plan-review`, `plan-address` | shipped |
| 4–6 | `build`, `code-review`, `code-address` | shipped |
| **7** | **`/flow:verify <n>`** | **not built** |
| **8** | **`/flow:ship`** | **not built** |
| — | **`/flow:run`** (orchestrates 4→5→6→7 per phase) | **not built** |
| — | **scale enforcement** | **stored, never enforced in code** |

`/flow:go` already orchestrates stages 1–3 and stops before any code is written.

---

## 7. `/flow:verify <n>`

**The gap it closes.** Gates prove the code compiles, lints and passes its unit
tests. They do not prove the feature *works*. In the project this loop came from,
the two defects a user actually found were green in tests the whole time. `verify`
is the stage that drives the real program.

**Three legs, derived from what the diff touches — not from a flag:**

- **cmd** — run the thing. A CLI gets invoked; a script gets executed.
- **api** — start the service on an ephemeral port, hit the endpoints the phase
  touched, kill it.
- **browser** — only when the diff touches frontend code.

**Already half-present, which is the thing to notice first.** `flow artifact <slug>
verify <n>` already returns `verify-p<n>.md`, and `build.md` already documents a
`verify`-*kind* phase. **Nothing writes that artifact.** A path producer with no
writer is exactly the defect class this loop exists to catch, and it is currently
sitting in our own code. Either build the stage or delete the kind.

**The constraint that should shape the design.** The browser leg cannot run
unattended. It needs a signed-in browser session and fixed local ports, and in a
checkout with many worktrees those ports collide. This is why `/flow:run` must halt
and hand back rather than attempt it. Do not design around this by mocking the
browser — a simulated browser check is worth less than no browser check, because it
reports green.

**Generalisation needed.** The original design assumed one project's stack. This
repo is now repo-agnostic, so the legs must be derived the way gates are: detected
from the repo, overridable per repo. The obvious shape is a `.flow/verify.conf`
sibling to `.flow/gates.conf`, but do not build it until a second repo needs it —
one concrete caller is not a pattern.

---

## 8. `/flow:ship`

Opens the PR across all phases and **stops**. It does not merge — that decision
stays with the human, by explicit design decision, not oversight.

Needs: an accumulated summary across every phase's reviews and responses, the
per-phase accept/reject counts, and anything a reviewer raised that was rejected.
A rejected blocker is the single most important thing to surface at ship time.

---

## `/flow:run`

Loops 4→5→6→7 for each phase so the operator stops typing six commands per phase.

**It removes typing, not checkpoints.** It must halt and hand back on:

- a `blocked` phase — `flow next` already exits non-zero and names the blocker, so
  the mechanism exists
- `max_rounds` exhaustion
- the browser leg of `verify`
- **any *rejected* blocker or major finding**

Stages 4–7 are where the same model grades its own homework. That is precisely where
an unattended loop should not run free.

---

## Scale

`light | standard | full`, set by the human at `init` (default `standard`), raisable
mid-flight with `flow set <slug> scale=…`. **Deliberately not chosen by the planner**
— that would be sizing the review applied to its own plan, before anyone knows what
the diff touches.

Intended effect, only the rows that actually vary:

| | `light` | `standard` | `full` |
|---|---|---|---|
| panel on plan | — | 2 lenses | 3 lenses |
| panel on code | 1 lens (`flow-codebase-truth`) | 2 lenses | 3 lenses |
| `verify` browser leg | — | if frontend touched | yes |
| `nit` findings | dropped | kept | kept |

Sol runs in every column.

**Current state: `validate_scale` accepts the three values and `new_manifest` stores
one. Nothing in `flow.sh` reads it.** The three review stages fetch it with
`flow get <slug> scale` and act on it *in prose* — an instruction to a model, not a
mechanism. `test_the_panel_is_still_gated_on_scale` pins only that the gating is
*stated*, and says so in its own docstring.

That may be the right answer — lens selection is a judgement, not a computation. But
it is currently undecided rather than decided. Decide it.

The original design also had "a diff touching auth or secrets forces at least
`standard` regardless". That rule was written for one specific codebase and does not
survive the move to a repo-agnostic tool. If it comes back, it comes back as repo
config.

---

## Known defects in what already shipped

Found by using the loop, not by reading it. None are blocking; all are real.

1. **Repeated `--commit` flags collapse to one.** `flow phase <slug> <n> --commit A
   --commit B` records only one. `cmd_phase` appends `--arg commit` per flag, so
   every occurrence binds the same `jq` variable and the append-if-absent filter
   dedupes them. **This one bites:** `base --phase` takes a phase's fallback baseline
   from `.commits[-1]`, so an under-recorded phase hands the next phase's review the
   wrong base. Workaround is one call per commit.

2. **`base_at` cannot be corrected once wrong.** It is stamped only by
   `status=building`, from current `HEAD`. Recording a late fix against an *earlier*
   phase makes that phase's last commit newer than everything in the next phase, so
   the fallback returns a base that yields an empty range. The error text suggests
   re-running `status=building`, which re-stamps `HEAD` — the same wrong value for an
   already-built phase. There is no CLI path to set it; it had to be hand-edited in
   `flow.json`. Observed in real use.

   The stage's own guard caught the symptom (`COMMITS` non-zero while
   `git log BASE..HEAD` is empty → stop), which is why this is a defect and not an
   incident. Keep that guard.

3. **A docs-only change gets `no gates apply`.** Correct by the reasoning in
   `flow.sh`'s gate-arm comment — no gate can observe a prose change — but nobody
   ever decided it explicitly.

---

## Open questions worth deciding, not just doing

- **Does the panel earn its cost?** Evidence from building it says yes: across two
  review rounds Sol alone found the blocker, and the panel alone found a fabricated
  convention quote, an untested CLI path, a read-only guarantee defeated by a scoped
  `Bash()` grant, and a config value read but never fetched. Neither channel
  subsumes the other. If that stops being true, cut to `flow-test-quality` alone —
  it is the only lens `sol.sh` does not already ask Sol for.

- **The accept rate is the weakest signal in the loop.** Two rounds ran at 94% and
  95% accepted. Every accepted correctness finding was reproduced by mutation first,
  and one round reversed a prior decision on argument — but a 21/22 rate is not
  evidence of judgement. Watch it. If it stays this high across unrelated projects,
  the triage stage is agreeing rather than judging, and the fix is in the prompt.

- **A lens should not ratify its own rulebook.** `flow-conventions` reviews changes
  to the very conventions file it judges against. It disclosed this itself, which is
  to its credit, and it is still not a check. Consider excluding the lens from diffs
  that touch the repo's conventions file, or requiring a human sign-off there.
