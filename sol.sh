#!/usr/bin/env bash
# Ask gpt-5.6-sol (OpenAI Codex CLI) for an adversarial review.
#
#   scripts/sol.sh plan <plan-file> <out-file>   review a written plan against the real codebase
#   scripts/sol.sh code <base-ref>  <out-file>   review the committed diff vs <base-ref>
#
# Sol runs read-only and never writes to the tree; its verdict lands in <out-file>.
# Auth comes from ~/.codex/auth.json (ChatGPT login) — no OPENAI_API_KEY needed.
#
# Prompts are built from QUOTED heredocs into a temp file and fed to codex on stdin.
# Do not "simplify" this to prompt=$(cat <<EOF ...): macOS ships bash 3.2, whose
# command-substitution scanner honours single quotes inside heredoc bodies. An odd
# number of apostrophes in the prose (plan's, repo's, ...) swallows the rest of the
# file and silently yields an EMPTY prompt. Quoted heredocs are immune.
set -euo pipefail

MODEL="${SOL_MODEL:-gpt-5.6-sol}"
EFFORT="${SOL_EFFORT:-high}"

mode="${1:-}"; target="${2:-}"; out="${3:-}"
if [ -z "$mode" ] || [ -z "$target" ] || [ -z "$out" ]; then
  echo "usage: sol.sh plan <plan-file> <out-file>" >&2
  echo "       sol.sh code <base-ref>  <out-file>" >&2
  exit 2
fi

command -v codex >/dev/null 2>&1 || { echo "sol.sh: codex CLI not on PATH" >&2; exit 127; }

# Resolve the output path before cd, so relative paths mean what the caller meant.
mkdir -p "$(dirname "$out")"
out="$(cd "$(dirname "$out")" && pwd)/$(basename "$out")"
cd "$(git rev-parse --show-toplevel)"

prompt_file="$(mktemp -t sol-prompt)"
trap 'rm -f "$prompt_file"' EXIT

# `codex exec review` has no -s/--sandbox flag, so the sandbox is pinned via -c for both modes.
common=(-m "$MODEL" -c model_reasoning_effort="$EFFORT" -c sandbox_mode="read-only" -o "$out")

emit_format() {
  cat <<'EOF'

Write your review as markdown in exactly this shape:

## Verdict: APPROVE | APPROVE-WITH-CHANGES | REJECT
One paragraph: the single most important thing the author should know.

### F1 — <short title>
- severity: blocker | major | minor | nit
- location: <file:line, or plan section>
- claim: what is wrong, in one sentence
- evidence: how you verified it — the file you read, the grep you ran, the signature you checked
- fix: the concrete change you would make

Repeat for F2, F3, ... Order findings most-severe first. If you find nothing at a
severity, say so rather than inventing filler.

Rules:
- Every finding needs evidence from the actual repository. If you cannot verify a
  claim by reading code, do not raise it — or mark it explicitly as `severity: nit`
  and say you could not verify it.
- Do not raise style, naming, or formatting preferences. This repo has its own
  conventions in CLAUDE.md if the repo has one — read it, and judge against it,
  not against your habits.
- Flag over-engineering as loudly as you flag bugs: speculative abstraction,
  config nobody asked for, error handling for impossible states.
- You are not required to find problems. APPROVE is a legitimate verdict.
EOF
}

case "$mode" in
  plan)
    [ -f "$target" ] || { echo "sol.sh: no such plan file: $target" >&2; exit 1; }
    {
      cat <<'EOF'
You are reviewing an engineering plan for the repository you are sitting in. You have
read-only access to the full codebase — use it.
EOF
      printf '\nPLAN UNDER REVIEW: %s\n' "$target"
      cat <<'EOF'

Read the plan. Then VERIFY IT AGAINST REALITY: open the files it names, check the
function signatures, routes, imports, and schemas it assumes, and confirm the code it
describes actually looks the way it claims. Do not trust the account of the codebase
given in the plan — check it with rg, git, and by reading files. Wrong assumptions
about existing code are the most valuable thing you can catch here.

If the repo has a CLAUDE.md, read it for the conventions of this repo and judge the plan against them.

Assess:
1. Does the model of the existing code in the plan match the actual code?
2. Will the approach work, or does it break on something already in the tree?
3. Is it the simplest approach that solves the stated problem?
4. What does it miss — edge cases, migrations, callers that also need updating?
5. Is anything in it unnecessary?
EOF
      emit_format
    } > "$prompt_file"
    codex exec "${common[@]}" - < "$prompt_file"
    ;;

  code)
    {
      cat <<'EOF'
You are reviewing a branch of the repository you are sitting in. You have read-only
access to the full codebase and to git — use both.
EOF
      printf '\nScope: every commit on this branch that is not on %s.\n' "$target"
      printf 'Start by reading the change yourself:\n'
      printf '  git log --oneline %s..HEAD\n' "$target"
      printf '  git diff %s...HEAD\n' "$target"
      cat <<'EOF'

If the repo has a CLAUDE.md, read it and judge against those conventions. Verify claims
by reading the surrounding code — check that callers, tests, and signatures agree with
what the diff assumes. Prioritise correctness bugs, then things the diff breaks
elsewhere in the tree, then unnecessary complexity.

If the branch carries a plan under .flow/plans/, you may read it for intent — but review
the code that is actually here, not the code the plan says should be here.
EOF
      emit_format
    } > "$prompt_file"
    # NOT `codex exec review --base`: that subcommand refuses a custom PROMPT
    # alongside --base, and the shared verdict/severity contract in emit_format is
    # what /flow:*-address parses. Sol scopes the diff itself via git instead.
    codex exec "${common[@]}" - < "$prompt_file"
    ;;

  *)
    echo "sol.sh: unknown mode '$mode' (expected 'plan' or 'code')" >&2
    exit 2
    ;;
esac

echo
echo "sol.sh: review written to $out"
