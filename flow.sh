#!/usr/bin/env bash
# Manifest CLI for the /flow development loop.
#
#   flow init <slug> --base <ref> [--scale s] [--parent <slug>]
#   flow adopt <slug> --base <ref> [--scale s]
#   flow resolve [slug]
#   flow base <slug> [--phase <n>]
#   flow check <slug>
#   flow next <slug>
#   flow gates <slug> [--phase <n>] [--baseline]
#   flow get <slug> <key>
#   flow set <slug> <key>=<value>
#   flow phase <slug> <n> [status=<s>] [kind=<k>] [--next-round]
#                         [--commit <sha>] [--blocked-on <text>]
#   flow artifact <slug> <kind> [phase-n] [lens]
#   flow resync <slug>
#   flow round <slug> <n>
#   flow sol <plan|code> …    hand the work to Sol, the non-Claude reviewer
#   flow root
#
# State lives in <plans-root>/<slug>/flow.json. The /flow commands are the only
# callers; each subcommand exists because some stage would otherwise re-derive the
# same fact from the filesystem in prose, and disagree.
#
# The plans root is <repo>/.flow/plans, resolved from the git COMMON dir rather
# than the worktree root. It should be gitignored, and a gitignored path does not
# propagate into worktrees, so every worktree of a repo must read and write ONE
# plans root or the state splits in half and the two review channels write to
# different trees. FLOW_ROOT overrides it, which is also what makes the tests
# hermetic.
#
# Gates are per-repo: `.flow/gates.conf` if it exists, otherwise detected from the
# repo's own manifests and lockfiles. Nothing here knows about any one project.
set -euo pipefail

command -v jq >/dev/null 2>&1 || { echo "flow: jq not on PATH" >&2; exit 127; }

# Where this script really lives, following the install symlink. `dirname $0` is
# ~/.local/bin when flow is installed, and sol.sh is not there.
self_dir() {
  local src="$0" dir
  while [ -L "$src" ]; do
    dir="$(cd -P "$(dirname "$src")" && pwd)"
    src="$(readlink "$src")"
    case "$src" in /*) ;; *) src="$dir/$src" ;; esac
  done
  cd -P "$(dirname "$src")" && pwd
}

die() { echo "flow: $*" >&2; exit 1; }

# Resolved once into a global. Called from inside $(...) an exit here would only
# kill the subshell, leaving an empty root and a second, misleading error computed
# against "/".
resolve_plans_root() {
  if [ -n "${FLOW_ROOT:-}" ]; then
    printf '%s' "$FLOW_ROOT"
    return
  fi
  local common
  common="$(git rev-parse --git-common-dir 2>/dev/null)" \
    || die "not inside a git repository (and FLOW_ROOT is unset)"
  # --git-common-dir is relative (".git") from the main checkout and absolute from
  # a worktree, so normalise before taking the dirname. `pwd -P` also resolves
  # symlinks: without it a checkout entered through a symlinked path disagrees
  # with its own worktrees about where the one plans root is.
  common="$(cd "$common" && pwd -P)"
  printf '%s/.flow/plans' "$(dirname "$common")"
}

slug_dir()  { printf '%s/%s' "$PLANS_ROOT" "$1"; }
manifest()  { printf '%s/flow.json' "$(slug_dir "$1")"; }

validate_slug() {
  case "$1" in
    ''|-*) die "invalid slug: '$1'" ;;
    *[!a-z0-9-]*) die "invalid slug '$1' — lowercase, digits and dashes only" ;;
  esac
}

validate_scale() {
  case "$1" in
    light|standard|full) ;;
    *) die "scale must be light|standard|full, got '$1'" ;;
  esac
}

# Validation belongs here, not only in init/adopt: every read and mutation path
# funnels through this, and slug_dir concatenates straight onto the root. Without
# it, `set ../outside stage=x` rewrites a manifest outside the plans root entirely.
require_manifest() {
  validate_slug "$1"
  [ -f "$(manifest "$1")" ] || die "no manifest for '$1' — run: flow adopt $1 --base <ref>"
}

# Phase numbers are compared numerically but also interpolated into filenames, so
# normalise once — otherwise `01` and `1` address the same phase while naming
# different files.
normalise_phase() {
  case "$1" in
    ''|*[!0-9]*) die "phase number must be a positive integer, got '$1'" ;;
  esac
  printf '%s' "$((10#$1))"
}

# Whole-file lock around read-modify-write. The `mv` in write_json is atomic; the
# read, transform and write around it are not, and without this 20 concurrent
# `--next-round` calls landed 1 bump and lost 19, every one of them exiting 0.
# macOS has no flock(1), so this is the portable mkdir idiom.
LOCK_DIR=""
release_lock() {
  [ -n "$LOCK_DIR" ] && rmdir "$LOCK_DIR" 2>/dev/null
  LOCK_DIR=""
  return 0
}

take_lock() {
  local lock="$1/.flow.lock" waited=0
  while ! mkdir "$lock" 2>/dev/null; do
    waited=$((waited + 1))
    [ "$waited" -lt 100 ] || die "timed out waiting for the lock at $lock"
    sleep 0.1
  done
  LOCK_DIR="$lock"
  trap release_lock EXIT INT TERM
}

# Atomic replace. The validity check is not paranoia: in a `producer | write_json`
# pipeline a failing producer closes stdin cleanly, so without it we would mv an
# EMPTY file over a live manifest. That regression was real — it wiped a manifest
# during Phase 1 testing. The `-s` test is what catches that; the jq parse is
# belt-and-braces for a malformed-but-non-empty producer.
write_json() {
  local file="$1" tmp
  tmp="$(mktemp "${file}.XXXXXX")" || die "cannot create a temp file beside $file"
  cat > "$tmp"
  if [ ! -s "$tmp" ] || ! jq -e . "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    die "refusing to write invalid/empty JSON to $file (upstream command failed)"
  fi
  mv "$tmp" "$file"
}

resolve_base() {
  local ref="$1" sha
  sha="$(git rev-parse --verify --quiet "${ref}^{commit}")" \
    || die "cannot resolve --base '$ref' to a commit"
  printf '%s' "$sha"
}

# Phases come from "## Phase <n> — <title>" headings. Fenced blocks are stripped
# first: a plan that *documents* the convention in a code sample would otherwise
# contribute a phantom phase. Duplicate numbers are rejected rather than merged —
# two phases sharing an n make every later per-phase lookup multi-valued, which
# produced an artifact filename with an embedded newline.
phases_from_plan() {
  local plan="$1"
  [ -f "$plan" ] || { printf '[]'; return; }
  awk '/^[[:space:]]*```/ { fenced = !fenced; next } !fenced' "$plan" \
    | sed -n 's/^#\{2,3\} *Phase *\([0-9][0-9]*\) *[—:-]* *\(.*\)$/\1\t\2/p' \
    | jq -R -s '
        [ split("\n")[] | select(length > 0) | split("\t")
          | { n: (.[0]|tonumber), title: (.[1] // ""), kind: "build",
              status: "todo", depends_on: [], round: 0,
              commits: [], blocked_on: null, base_at: null } ]
        | if (group_by(.n) | map(select(length > 1)) | length) > 0
          then error("duplicate phase numbers in the plan")
          else . end
        # Sequential by default: each phase depends on the one before it in the
        # plan (by position, not n-1, so a plan numbered 1,3,5 still chains).
        # Fail-safe — "skip the blocked phase and carry on" is only sound when the
        # plan has said which phases are genuinely independent, so the default
        # must be that none are. Declare independence with `phase --depends-on`.
        | sort_by(.n) as $ps
        | [ range(0; $ps | length) as $i
            | $ps[$i] + { depends_on: (if $i > 0 then [ $ps[$i-1].n ] else [] end) } ]
      '
}

# A plan with no "## Phase" headings is one lump of work, and saying so is more
# faithful than either of the alternatives. Writing `phases: []` leaves every later
# `phase`/`artifact` call dead ("has no phase 1"); refusing outright dead-ends the
# 25 of 30 existing plans that predate the convention, whose only remedy would be
# hand-editing a finished plan to satisfy a parser.
ensure_phases() {
  local phases="$1" title="$2"
  if [ "$(printf '%s' "$phases" | jq 'length')" -eq 0 ]; then
    jq -n --arg t "$title" \
      '[{ n: 1, title: $t, kind: "build", status: "todo", depends_on: [],
          round: 0, commits: [], blocked_on: null, base_at: null }]'
  else
    printf '%s' "$phases"
  fi
}

new_manifest() {
  local slug="$1" base_ref="$2" base_symbolic="$3" scale="$4" phases="$5" parent="$6"
  jq -n \
    --arg slug "$slug" --arg base_ref "$base_ref" --arg base_symbolic "$base_symbolic" \
    --arg scale "$scale" --arg branch "$slug" --argjson phases "$phases" \
    --argjson parent "$parent" \
    '{ slug: $slug, scale: $scale, base_ref: $base_ref,
       base_symbolic: $base_symbolic, parent_slug: $parent, branch: $branch,
       stage: "plan", max_rounds: 3, gate_baseline: [], phases: $phases }'
}

# `shift 2` on a trailing flag returns non-zero and `set -e` then kills the script
# before any die() runs — a typo produced exit 1 with zero bytes of output. The
# callers here are agents, which would report "the command failed" and nothing else.
need_value() { [ -n "${2:-}" ] || die "$1 needs a value"; }

# The plans root sits inside the repo, so an un-ignored .flow/ turns flow's own
# state into "changed files": your plan.md matches a `*.md` gate rule and the loop
# starts gating itself. Warned once at setup, where it is cheap to fix, rather than
# left to surface later as an inexplicable gate.
warn_if_not_ignored() {
  # Scoped by "is the plans root inside this repo", not by "is FLOW_ROOT set" — a
  # root outside the tree cannot be gated by it either way, and keying on the
  # override silently disabled the check for anyone who uses one.
  local top; top="$(git rev-parse --show-toplevel 2>/dev/null)" || return 0
  case "$PLANS_ROOT" in "$top"/*) ;; *) return 0 ;; esac
  git -C "$top" check-ignore -q .flow 2>/dev/null && return 0
  echo "flow: .flow/ is not gitignored. Add it — otherwise flow's own plans and" >&2
  echo "  reviews count as changed files and trigger this repo's own gates." >&2
}

cmd_init() {
  local slug="${1:-}"; shift || true
  [ -n "$slug" ] || die "usage: flow init <slug> --base <ref> [--scale s]"
  validate_slug "$slug"
  warn_if_not_ignored

  local base="" scale="standard" parent=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --base)   need_value "init: --base" "${2:-}"; base="$2"; shift 2 ;;
      --scale)  need_value "init: --scale" "${2:-}"; scale="$2"; shift 2 ;;
      --parent) need_value "init: --parent" "${2:-}"; parent="$2"; shift 2 ;;
      *) die "init: unknown argument '$1'" ;;
    esac
  done
  validate_scale "$scale"

  # Stacked work: the next slug branches off a parent whose PR is still open, and
  # `origin/main` does not contain it. Naming the parent defaults the base to its
  # branch, so the base ref is stated once instead of remembered.
  #
  # The FLAG has a reader (it resolves the base, below). The stored `parent_slug`
  # does not yet — it is recorded for the ship stage, which does not exist. Nothing
  # validates it against cycles or dangling slugs, which is harmless only while it
  # stays write-only. Give it a reader or drop it; do not let it drift into being
  # trusted.
  local parent_json="null"
  if [ -n "$parent" ]; then
    require_manifest "$parent"
    parent_json="$(jq -n --arg p "$parent" '$p')"
    if [ -z "$base" ]; then
      base="$(jq -r '.branch' "$(manifest "$parent")")"
      git rev-parse --verify --quiet "${base}^{commit}" >/dev/null \
        || die "init: parent '$parent' names branch '$base', which does not exist yet — build the parent first, or pass --base explicitly"
    fi
  fi
  [ -n "$base" ] || die "init: --base <ref> is required (or --parent <slug> to inherit it)"

  local dir; dir="$(slug_dir "$slug")"
  [ -f "$dir/flow.json" ] && die "manifest already exists: $dir/flow.json"

  # Assigned, not inlined into the call: `die` inside $(...) exits only the
  # subshell, so an unresolvable ref would sail past and write an empty base_ref
  # with exit 0. `set -e` does catch a failing assignment.
  local sha; sha="$(resolve_base "$base")"
  local phases; phases="$(phases_from_plan "$dir/plan.md")"
  phases="$(ensure_phases "$phases" "$slug")"

  mkdir -p "$dir"
  new_manifest "$slug" "$sha" "$base" "$scale" "$phases" "$parent_json" \
    | write_json "$dir/flow.json"
  printf '%s\n' "$dir/flow.json"
}

cmd_adopt() {
  local slug="${1:-}"; shift || true
  [ -n "$slug" ] || die "usage: flow adopt <slug> --base <ref> [--scale s]"
  validate_slug "$slug"
  warn_if_not_ignored

  local base="" scale="standard"
  while [ $# -gt 0 ]; do
    case "$1" in
      --base)  need_value "adopt: --base" "${2:-}"; base="$2"; shift 2 ;;
      --scale) need_value "adopt: --scale" "${2:-}"; scale="$2"; shift 2 ;;
      *) die "adopt: unknown argument '$1'" ;;
    esac
  done
  [ -n "$base" ] || die "adopt: --base <ref> is required"
  validate_scale "$scale"

  local dir; dir="$(slug_dir "$slug")"
  [ -d "$dir" ] || die "adopt: no such slug directory: $dir"
  [ -f "$dir/flow.json" ] && die "adopt: manifest already exists: $dir/flow.json"
  # A directory holding only review artifacts is exactly the shape `resolve` exists
  # to skip; adopting one would hand it a manifest and let it win the race.
  [ -f "$dir/plan.md" ] || die "adopt: $dir has no plan.md — nothing to adopt"

  local phases
  phases="$(phases_from_plan "$dir/plan.md")" \
    || die "adopt: cannot infer phases from $dir/plan.md (see the error above)"
  phases="$(ensure_phases "$phases" "$slug")"

  local sha; sha="$(resolve_base "$base")"
  new_manifest "$slug" "$sha" "$base" "$scale" "$phases" null \
    | write_json "$dir/flow.json"
  printf '%s\n' "$dir/flow.json"
}

# The base ref, and the assertion every review and gate stage owes it.
#
# base_ref is pinned as a SHA because a symbolic name moves. But a pinned SHA
# rots the other way: this repo squash-merges, so the moment a parent branch
# lands, the pinned commit stops being an ancestor of HEAD and every three-dot
# `base_ref...HEAD` silently swallows all the unrelated main traffic since. That
# is not hypothetical — verified live at 35 files / 2975 insertions wide.
#
# So `check` is a precondition, not a diagnostic: it refuses rather than warns.
cmd_base() {
  local slug="${1:-}"; shift || true
  [ -n "$slug" ] || die "usage: flow base <slug> [--phase <n>]"
  require_manifest "$slug"

  local phase=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --phase) need_value "base: --phase" "${2:-}"; phase="$(normalise_phase "$2")"; shift 2 ;;
      *) die "base: unknown argument '$1'" ;;
    esac
  done

  # A phase is reviewed against the phase before it, not against the slug's base —
  # otherwise phase 4's review re-reads phases 1-3 and pays Sol's ~6 minutes to
  # re-derive findings already triaged. Walk back to the most recent phase that
  # actually produced commits: a verify- or decision-kind phase contributes none,
  # and skipping it would review an empty range.
  if [ -n "$phase" ]; then
    # Refuse an out-of-range phase rather than falling through to the branch-wide
    # base: silently widening the scope on a typo is the one behaviour every other
    # subcommand refuses.
    jq -e --argjson n "$phase" 'any(.phases[]; .n == $n)' "$(manifest "$slug")" >/dev/null 2>&1 \
      || die "base: slug '$slug' has no phase $phase"
    local prev
    # base_at, stamped when the phase started building, is authoritative: it is the
    # only value that survives out-of-order work. Falling back to "the previous
    # phase's last commit" is for phases adopted before the stamp existed.
    #
    # In the fallback, select on length first: `.commits[-1]` on an empty array
    # yields null, and a trailing null then wins `last`, so a commit-less phase
    # dragged the baseline back to the slug base instead of being skipped.
    prev="$(jq -r --argjson n "$phase" '
        first(.phases[] | select(.n == $n) | .base_at // empty)
        // ( [ .phases[]
               | select(.n < $n)
               | select((.commits | length) > 0)
               | .commits[-1] ] | last )
        // empty' \
      "$(manifest "$slug")")"
    if [ -n "$prev" ]; then
      git rev-parse --verify --quiet "${prev}^{commit}" >/dev/null \
        || die "phase $phase's baseline commit $prev is not in this repo"
      # Existing is not enough: `git diff <base>` is two-dot, so a non-ancestor
      # baseline yields the symmetric difference and fires every gate in the matrix
      # on an unrelated change. Safe direction, but the gate list stops meaning
      # anything — and it is the same rot cmd_check guards for base_ref.
      git merge-base --is-ancestor "$prev" HEAD 2>/dev/null \
        || die "phase $phase's baseline $prev is not an ancestor of HEAD — the phase was rebased or built elsewhere; re-stamp it by restarting the phase (status=building)"
      printf '%s\n' "$prev"
      return
    fi
  fi

  local base; base="$(jq -r '.base_ref // empty' "$(manifest "$slug")")"
  # Refuse rather than print an empty line at exit 0: the caller substitutes this
  # straight into `git switch -c <branch> "$BASE"`, and an empty base turns a
  # manifest problem into a confusing "invalid reference" two commands later.
  [ -n "$base" ] || die "slug '$slug' has no base_ref — re-pin it with: flow set $slug base_ref=<ref>"
  git rev-parse --verify --quiet "${base}^{commit}" >/dev/null \
    || die "slug '$slug' has base_ref '$base', which is not a commit in this repo"

  # Existing is not the same as usable. `check` guards the branch that already
  # exists, but it structurally cannot guard the branch about to be CREATED here:
  # once you branch from the base, the base is an ancestor by construction and
  # every later check passes. So the orphan test belongs on this side.
  #
  # A base contained in no branch at all has been squash-merged and its branch
  # deleted — the normal end of a parent PR. Branching there produces a PR that
  # re-applies work already in main.
  if [ -z "$(git branch --all --contains "$base" 2>/dev/null)" ]; then
    echo "flow: base_ref $base for '$slug' is contained in no branch." >&2
    echo "  It was pinned from '$(jq -r '.base_symbolic' "$(manifest "$slug")")'," >&2
    echo "  which has most likely squash-merged and been deleted. Branching here" >&2
    echo "  would carry work that is already upstream into this PR." >&2
    echo "  Re-pin to the commit that CONTAINS that work, confirming first with:" >&2
    echo "      git diff --stat <candidate>...HEAD" >&2
    echo "  then: scripts/flow set $slug base_ref=<candidate>" >&2
    exit 1
  fi
  printf '%s\n' "$base"
}

# Which phase to work on when the caller does not say. Ordered by n, skipping
# anything done or blocked, and refusing a phase whose dependencies are unmet —
# "skip to the next one" is only safe because depends_on says what may be skipped.
# The round lives inside .phases[], so `get` cannot reach it — and code-address is
# told to escalate at max_rounds, which needs both operands.
cmd_round() {
  local slug="${1:-}" raw_n="${2:-}"
  [ -n "$slug" ] && [ -n "$raw_n" ] || die "usage: flow round <slug> <n>"
  require_manifest "$slug"
  local n; n="$(normalise_phase "$raw_n")"
  jq -er --argjson n "$n" 'first(.phases[] | select(.n == $n) | .round)' "$(manifest "$slug")" \
    || die "round: slug '$slug' has no phase $n"
}

cmd_next() {
  local slug="${1:-}"
  [ -n "$slug" ] || die "usage: flow next <slug>"
  require_manifest "$slug"

  local n
  n="$(jq -r '
        [ .phases[] ] as $all
        | ( [ $all[] | select(.status == "done") | .n ] ) as $done
        | first(
            $all
            | sort_by(.n)[]
            | select(.status != "done" and .status != "blocked")
            | select( [ .depends_on[]? | select( . as $d | ($done | index($d)) == null ) ] | length == 0 )
            | .n
          ) // empty
      ' "$(manifest "$slug")")"

  if [ -z "$n" ]; then
    # Distinguish "all finished" from "stuck", because they need opposite responses.
    local blocked
    blocked="$(jq -r '[ .phases[] | select(.status == "blocked") ] | length' "$(manifest "$slug")")"
    if [ "$blocked" -gt 0 ]; then
      jq -r '.phases[] | select(.status == "blocked")
             | "  phase \(.n) (\(.title)) is blocked on: \(.blocked_on // "<unrecorded>")"' \
        "$(manifest "$slug")" >&2
      die "no phase is actionable — the blockers above are yours to resolve"
    fi
    die "every phase of '$slug' is done"
  fi
  printf '%s\n' "$n"
}

cmd_check() {
  local slug="${1:-}"
  [ -n "$slug" ] || die "usage: flow check <slug>"
  require_manifest "$slug"
  local f base sym branch head
  f="$(manifest "$slug")"
  base="$(jq -r '.base_ref' "$f")"
  sym="$(jq -r '.base_symbolic' "$f")"
  branch="$(jq -r '.branch' "$f")"

  # The manifest is shared by every worktree of this repo, so ancestry alone is not
  # enough: any branch descended from the base would satisfy it, and the review
  # would run against whatever tree happened to be checked out.
  head="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)"
  if [ "$head" != "$branch" ]; then
    echo "flow: slug '$slug' expects branch '$branch' but HEAD is '$head'." >&2
    echo "  Reviewing or gating from the wrong tree would compare unrelated commits." >&2
    echo "  Switch to it (or the worktree holding it) first: git switch $branch" >&2
    exit 1
  fi

  git rev-parse --verify --quiet "${base}^{commit}" >/dev/null \
    || die "base_ref $base is not a commit in this repo — was it garbage-collected or never fetched?"

  if ! git merge-base --is-ancestor "$base" HEAD 2>/dev/null; then
    # Deliberately NOT a runnable re-pin command. `git merge-base HEAD <sym>`
    # returns the OLD fork point, which silences this check while leaving the
    # squashed parent's changes inside base...HEAD — verified: the parent's file
    # still appears in the diff. Picking the replacement is a judgement call, and
    # the loop surfaces it and waits rather than guessing.
    echo "flow: base_ref $base is no longer an ancestor of HEAD." >&2
    echo "  It was pinned from '$sym'. If that branch squash-merged, the pinned" >&2
    echo "  commit is orphaned, and base...HEAD would include work that is not" >&2
    echo "  this branch's." >&2
    echo "  Do NOT reach for 'git merge-base HEAD $sym' — that is the pre-parent" >&2
    echo "  fork point. It makes this check pass while the parent's changes stay" >&2
    echo "  in the diff." >&2
    echo "  Find the commit on the current upstream that CONTAINS the parent's" >&2
    echo "  work (usually its squash commit), confirm with:" >&2
    echo "      git diff --stat <candidate>...HEAD" >&2
    echo "  and only then: scripts/flow set $slug base_ref=<candidate>" >&2
    exit 1
  fi
  printf '%s\n' "$base"
}

# Re-read plan.md and merge its phases into the manifest.
#
# init parses phases at plan time, but /flow:plan-address then rewrites plan.md —
# that is its whole job. The moment a review says "phase 2 is really two phases" and
# the planner accepts, the manifest is stale, and every later stage addresses work
# by phase number. Without this there is no repair: init and adopt both refuse an
# existing manifest, and `set` will not touch the phases array.
#
# Merge, never replace: progress lives only here. A phase whose n survives keeps its
# status, round, commits, blocked_on and base_at; a new n arrives as todo. Dropping
# a phase that already has commits would orphan reviewed work, so that refuses.
cmd_resync() {
  local slug="${1:-}"
  [ -n "$slug" ] || die "usage: flow resync <slug>"
  require_manifest "$slug"
  local dir f parsed
  dir="$(slug_dir "$slug")"
  f="$(manifest "$slug")"
  [ -f "$dir/plan.md" ] || die "resync: $dir has no plan.md"

  parsed="$(phases_from_plan "$dir/plan.md")" \
    || die "resync: cannot parse phases from $dir/plan.md (see the error above)"
  parsed="$(ensure_phases "$parsed" "$slug")"

  local orphaned
  orphaned="$(jq -r --argjson new "$parsed" '
      [ $new[].n ] as $keep
      | [ .phases[] | select((.commits | length) > 0)
          | select(.n as $n | ($keep | index($n)) == null) | .n ]
      | join(", ")' "$f")"
  [ -z "$orphaned" ] \
    || die "resync: phase(s) $orphaned have commits but are gone from plan.md — reconcile by hand"

  take_lock "$dir"
  jq --argjson new "$parsed" '
      .phases as $old
      | .phases = [ $new[]
          | . as $n
          # `( $old[] | select(…) ) as $prev` yields NOTHING when there is no
          # match, and an empty binding drops the whole element — so every newly
          # added phase silently vanished. Collect into an array and take first.
          | ( [ $old[] | select(.n == $n.n) ] | first ) as $prev
          | if $prev then
              $n + { status: $prev.status, round: $prev.round,
                     commits: $prev.commits, blocked_on: $prev.blocked_on,
                     base_at: $prev.base_at, kind: $prev.kind,
                     depends_on: $prev.depends_on }
            else . end ]' "$f" | write_json "$f"
  release_lock
  jq -r '"resynced: \(.phases | length) phase(s) — " + ([.phases[] | "\(.n) \(.status)"] | join(", "))' "$f"
}

cmd_resolve() {
  if [ -n "${1:-}" ]; then
    require_manifest "$1"
    printf '%s\n' "$1"
    return
  fi
  [ -d "$PLANS_ROOT" ] || die "no plans root at $PLANS_ROOT"
  # `ls -td` rather than a shell `-nt` loop: bash 3.2's `-nt` compares whole
  # seconds, so two slugs touched within the same second tied and the winner fell
  # back to glob order — resolving to the wrong slug. ls sorts sub-second.
  # `|| true`: with no match, ls exits non-zero and `set -o pipefail` would kill
  # the script here — exit 1 with an empty stderr, instead of the message below.
  local newest
  newest="$(ls -td "$PLANS_ROOT"/*/flow.json 2>/dev/null | head -1 || true)"
  [ -n "$newest" ] \
    || die "no slug has a flow.json under $PLANS_ROOT — run: flow adopt <slug> --base <ref>"
  basename "$(dirname "$newest")"
}

cmd_get() {
  local slug="${1:-}" key="${2:-}"
  [ -n "$slug" ] && [ -n "$key" ] || die "usage: flow get <slug> <key>"
  require_manifest "$slug"
  local f; f="$(manifest "$slug")"
  # has() rather than jq -e's truthiness: `jq -e` exits 1 when the result is null
  # or false, so a present-but-null field was indistinguishable from a missing one,
  # and reported the wrong error after already printing "null" to stdout.
  jq -e --arg k "$key" 'has($k)' "$f" >/dev/null 2>&1 || die "no such key: $key"
  jq -r --arg k "$key" \
    '.[$k] | if type == "array" or type == "object" then tojson else . end' "$f"
}

# Only fields a stage legitimately sets. Without a whitelist, `set <slug> phases=x`
# replaced the phase array with the string "x" and exited 0; the damage surfaced
# later as a wrong error from an unrelated subcommand.
cmd_set() {
  local slug="${1:-}" pair="${2:-}"
  [ -n "$slug" ] && [ -n "$pair" ] || die "usage: flow set <slug> <key>=<value>"
  require_manifest "$slug"
  case "$pair" in *=*) ;; *) die "set: expected <key>=<value>, got '$pair'" ;; esac
  local key="${pair%%=*}" value="${pair#*=}"

  case "$key" in
    scale) validate_scale "$value" ;;
    stage)
      case "$value" in
        plan|plan-review|plan-address|build|ship|done) ;;
        *) die "set: invalid stage '$value'" ;;
      esac ;;
    base_ref)
      # Validated, not taken on trust. `set base_ref=$(some-command-that-failed)`
      # otherwise stores an empty string and exits 0, and the damage surfaces as
      # `git switch -c <branch> ""` in a later stage.
      value="$(resolve_base "$value")" ;;
    branch|base_symbolic|parent_slug) ;;
    max_rounds)
      case "$value" in ''|*[!0-9]*) die "set: max_rounds must be a number" ;; esac ;;
    *) die "set: '$key' is not settable (stage, scale, branch, base_ref, base_symbolic, parent_slug, max_rounds)" ;;
  esac

  local f; f="$(manifest "$slug")"
  take_lock "$(slug_dir "$slug")"
  if [ "$key" = "max_rounds" ]; then
    jq --arg k "$key" --argjson v "$value" '.[$k] = $v' "$f" | write_json "$f"
  else
    jq --arg k "$key" --arg v "$value" '.[$k] = $v' "$f" | write_json "$f"
  fi
  release_lock
}

cmd_phase() {
  local slug="${1:-}" raw_n="${2:-}"; shift 2 2>/dev/null || true
  [ -n "$slug" ] && [ -n "$raw_n" ] \
    || die "usage: flow phase <slug> <n> [status=…] [kind=…] [--next-round] [--commit sha] [--blocked-on text]"
  require_manifest "$slug"
  local n; n="$(normalise_phase "$raw_n")"

  local f; f="$(manifest "$slug")"
  jq -e --argjson n "$n" 'any(.phases[]; .n == $n)' "$f" >/dev/null 2>&1 \
    || die "phase: slug '$slug' has no phase $n"

  if [ $# -eq 0 ]; then
    jq -er --argjson n "$n" 'first(.phases[] | select(.n == $n))' "$f"
    return
  fi

  local filter='.' args=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --next-round)
        filter="$filter | (.phases[] | select(.n == \$n) | .round) |= . + 1"; shift ;;
      --commit)
        need_value "phase: --commit" "${2:-}"
        args+=(--arg "commit" "$2")
        # Append-if-absent, NOT `unique`: jq's unique sorts, and later stages take a
        # phase's review baseline from its LAST recorded commit. Sorting hashes
        # lexically would hand them an arbitrary one.
        filter="$filter | (.phases[] | select(.n == \$n) | .commits) |= (if index(\$commit) == null then . + [\$commit] else . end)"
        shift 2 ;;
      --unblock)
        # The documented way back. Without it the only route was `status=todo`,
        # which nothing named, and the stale question survived as a lie about the
        # phase's state.
        filter="$filter | (.phases[] | select(.n == \$n) | .blocked_on) = null"
        filter="$filter | (.phases[] | select(.n == \$n) | .status) = \"todo\""
        shift ;;
      --blocked-on)
        need_value "phase: --blocked-on" "${2:-}"
        args+=(--arg "blocked" "$2")
        filter="$filter | (.phases[] | select(.n == \$n) | .blocked_on) = \$blocked"
        filter="$filter | (.phases[] | select(.n == \$n) | .status) = \"blocked\""
        shift 2 ;;
      --depends-on)
        need_value "phase: --depends-on" "${2:-}"
        local deps="$2" deps_json
        if [ "$deps" = none ]; then
          deps_json='[]'
        else
          deps_json="$(printf '%s' "$deps" | tr ',' '\n' | jq -R -s \
            '[ split("\n")[] | select(length > 0) | tonumber ]')" \
            || die "phase: --depends-on takes 'none' or a comma-separated list of phase numbers"
        fi
        args+=(--argjson "deps" "$deps_json")
        filter="$filter | (.phases[] | select(.n == \$n) | .depends_on) = \$deps"
        shift 2 ;;
      status=*)
        local s="${1#status=}"
        case "$s" in
          todo|building|review|address|verify|blocked|done) ;;
          *) die "phase: invalid status '$s'" ;;
        esac
        # Starting work is the one transition worth guarding. Passing an explicit
        # phase number bypasses `next`, so without this `/flow:build 2` would set a
        # blocked phase to building and switch branches before anything noticed.
        if [ "$s" = building ]; then
          local cur unmet
          cur="$(jq -r --argjson n "$n" 'first(.phases[]|select(.n==$n)|.status)' "$f")"
          [ "$cur" != blocked ] || die "phase: phase $n is blocked on: $(jq -r --argjson n "$n" 'first(.phases[]|select(.n==$n)|.blocked_on // "<unrecorded>")' "$f")
  Resolve it, then: flow phase $slug $n status=todo"
          unmet="$(jq -r --argjson n "$n" '
            [ .phases[] | select(.status == "done") | .n ] as $done
            | [ .phases[] | select(.n == $n) | .depends_on[]?
                | select(. as $d | ($done | index($d)) == null) ] | join(", ")' "$f")"
          [ -z "$unmet" ] \
            || die "phase: phase $n depends on phase(s) $unmet, which are not done"
          # Freeze the review baseline here. Deriving it later from "the previous
          # phase's last commit" breaks on out-of-order work: build 1, build 3,
          # then resume 2, and phase 2's diff would swallow phase 3.
          args+=(--arg "base_at" "$(git rev-parse HEAD)")
          filter="$filter | (.phases[] | select(.n == \$n) | .base_at) //= \$base_at"
        fi
        args+=(--arg "status" "$s")
        filter="$filter | (.phases[] | select(.n == \$n) | .status) = \$status"
        # Any move off `blocked` clears the question, so a stale one cannot linger
        # and misreport why a later phase will not start.
        [ "$s" = blocked ] \
          || filter="$filter | (.phases[] | select(.n == \$n) | .blocked_on) = null"
        shift ;;
      kind=*)
        local k="${1#kind=}"
        case "$k" in build|verify|decision) ;; *) die "phase: invalid kind '$k'" ;; esac
        args+=(--arg "kind" "$k")
        filter="$filter | (.phases[] | select(.n == \$n) | .kind) = \$kind"
        shift ;;
      *) die "phase: unknown argument '$1'" ;;
    esac
  done

  take_lock "$(slug_dir "$slug")"
  # ${args[@]+…} guards the empty-array case: macOS ships bash 3.2, where a bare
  # "${args[@]}" under `set -u` is an unbound-variable error, not an empty expansion.
  jq --argjson n "$n" ${args[@]+"${args[@]}"} "$filter" "$f" | write_json "$f"
  release_lock
}

# One producer for artifact paths. The convention carries BOTH axes: round is
# per-phase, so without p<n> phase 1 round 1 and phase 4 round 1 are the same file
# and the second silently destroys the first.
cmd_artifact() {
  local slug="${1:-}" kind="${2:-}" raw_n="${3:-}" lens="${4:-}"
  [ -n "$slug" ] && [ -n "$kind" ] || die "usage: flow artifact <slug> <kind> [phase-n] [lens]"
  require_manifest "$slug"
  local dir; dir="$(slug_dir "$slug")"

  # Resolved eagerly, not inside the printf: `die` in a command substitution only
  # exits the subshell, so an inline failure printed a path with a blank round and
  # exited 0. `first(...)` keeps it single-valued.
  local n="" round=""
  case "$kind" in
    review-code|review-code-response|review-code-panel|verify|diff)
      [ -n "$raw_n" ] || die "artifact: kind '$kind' needs a phase number"
      n="$(normalise_phase "$raw_n")"
      round="$(jq -er --argjson n "$n" \
        'first(.phases[] | select(.n == $n) | .round)' "$(manifest "$slug")" 2>/dev/null)" \
        || die "artifact: slug '$slug' has no phase $n"
      ;;
  esac

  case "$kind" in
    plan)                  printf '%s/plan.md\n' "$dir" ;;
    review-plan)           printf '%s/review-plan.md\n' "$dir" ;;
    review-plan-response)  printf '%s/review-plan-response.md\n' "$dir" ;;
    review-plan-panel)
      [ -n "$lens" ] || die "artifact: review-plan-panel needs a lens"
      printf '%s/review-plan-panel-%s.md\n' "$dir" "$lens" ;;
    review-code)
      printf '%s/review-code-p%s-r%s.md\n' "$dir" "$n" "$round" ;;
    review-code-response)
      printf '%s/review-code-response-p%s-r%s.md\n' "$dir" "$n" "$round" ;;
    review-code-panel)
      [ -n "$lens" ] || die "artifact: review-code-panel needs a lens"
      printf '%s/review-code-panel-%s-p%s-r%s.md\n' "$dir" "$lens" "$n" "$round" ;;
    verify)
      printf '%s/verify-p%s.md\n' "$dir" "$n" ;;
    diff)
      # The panel lenses have no Bash, so the orchestrator writes the diff for them
      # to read. It is an artifact like any other; hand-building the path outside
      # this function is how the naming convention gets a second producer.
      printf '%s/diff-p%s-r%s.patch\n' "$dir" "$n" "$round" ;;
    *) die "artifact: unknown kind '$kind'" ;;
  esac
}

# The gates that apply to a change, derived from what it touches.
#
# The path set is base-to-WORKING-TREE plus untracked, not `base...HEAD`: build and
# address run their gates before committing, so a three-dot diff between committed
# trees cannot see the very changes being gated.
changed_paths() {
  local base="$1" top
  top="$(git rev-parse --show-toplevel)"
  {
    git diff --name-only "$base" 2>/dev/null || true
    # Anchored at the repo root: `ls-files --others` lists only what is under the
    # CURRENT directory and prints it relative to there, so running gates from a
    # subdirectory dropped the untracked set entirely — and reported
    # "no gates apply for this diff", the exact silent green this exists to stop.
    git -C "$top" ls-files --others --exclude-standard 2>/dev/null || true
  } | sed '/^$/d' | sort -u
}

# Silent failure modes that make a gate result a lie. Every warning is collected —
# an early return here once suppressed the second warning whenever the first was
# also true, which is exactly the fresh-clone case where both are.
gate_preflight() {
  local need_py="$1" need_node="$2" repo
  repo="$(git rev-parse --show-toplevel)"
  exec 3>&1 1>&2

  if [ "$need_py" = 1 ] && [ ! -x "$repo/.venv/bin/python" ]; then
    echo "# PREFLIGHT: no $repo/.venv — the Python gates below fall back to"
    echo "#   python3 on PATH, which is a different interpreter with different"
    echo "#   packages. Create the venv first if this repo expects one."
  fi
  if [ "$need_node" = 1 ] && [ ! -d "$repo/node_modules" ]; then
    echo "# PREFLIGHT: node_modules is absent (gitignored, so absent in every"
    echo "#   fresh clone and worktree). Install before trusting the JS gates."
  fi
  exec 1>&3 3>&-
}

# The per-repo override. One rule per line:
#
#     <path-glob><TAB><command>
#
# A rule fires when any changed path matches its glob (a shell case-pattern, so
# `src/*` and `*.py` both work). Each command is emitted once, in file order,
# however many paths matched. Blank lines and # comments are ignored.
#
# Presence of the file REPLACES detection outright rather than adding to it.
# Merging the two would leave a repo unable to turn a detected gate off, and a
# gate you cannot remove is one you will eventually learn to ignore.
GATES_CONF=".flow/gates.conf"

gates_from_conf() {
  local conf="$1" paths="$2" p rule glob cmd matched emitted=0
  while IFS= read -r rule || [ -n "$rule" ]; do
    case "$rule" in ''|'#'*) continue ;; esac
    # Tab-separated. A single space is legal inside a glob and inside a command,
    # so it cannot be the separator; requiring a tab keeps both halves unambiguous.
    case "$rule" in
      *"$(printf '\t')"*) ;;
      *) echo "# SKIPPED (no tab between glob and command): $rule" >&2; continue ;;
    esac
    glob="${rule%%$(printf '\t')*}"
    cmd="${rule#*$(printf '\t')}"
    # Collapse a run of tabs so `glob<TAB><TAB>cmd` aligns in an editor.
    while case "$cmd" in "$(printf '\t')"*) true ;; *) false ;; esac; do
      cmd="${cmd#$(printf '\t')}"
    done
    if [ -z "$glob" ] || [ -z "$cmd" ]; then
      echo "# SKIPPED (empty glob or command): $rule" >&2; continue
    fi
    matched=0
    while IFS= read -r p; do
      [ -n "$p" ] || continue
      case "$p" in $glob) matched=1; break ;; esac
    done <<EOF
$paths
EOF
    if [ "$matched" = 1 ]; then printf '%s\n' "$cmd"; emitted=1; fi
  done < "$conf"
  [ "$emitted" = 1 ]
}

# Does this repo configure the tool at all? A gate for a tool the repo never set
# up fails for the wrong reason, which is worse than not running it.
declares() { grep -q "$1" "$2" 2>/dev/null; }

# Detection fires on the intersection of "the diff touched this language" and
# "the repo is set up for this tool". Either half alone yields gates that cannot
# observe the change, or cannot run at all.
gates_detected() {
  local paths="$1" repo="$2" p emitted=0
  local py=0 node=0 go=0 rust=0 sh_paths=""
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    case "$p" in
      *.py) py=1 ;;
      *.ts|*.tsx|*.js|*.jsx|*.mjs|*.cjs|package.json) node=1 ;;
      *.go) go=1 ;;
      *.rs) rust=1 ;;
    esac
    case "$p" in *.sh) sh_paths="$sh_paths$p
" ;;
    esac
  done <<EOF
$paths
EOF

  local need_py=0 need_node=0
  if [ "$py" = 1 ] && { [ -f "$repo/pyproject.toml" ] || [ -f "$repo/setup.py" ]; }; then
    need_py=1
  fi
  if [ "$node" = 1 ] && [ -f "$repo/package.json" ]; then need_node=1; fi
  gate_preflight "$need_py" "$need_node"

  if [ "$need_py" = 1 ]; then
    local PY="python3"
    [ -x "$repo/.venv/bin/python" ] && PY=".venv/bin/python"
    [ -d "$repo/tests" ] && { echo "$PY -m pytest tests/ -q"; emitted=1; }
    declares ruff "$repo/pyproject.toml" && { echo "$PY -m ruff check ."; emitted=1; }
    declares mypy "$repo/pyproject.toml" && { echo "$PY -m mypy ."; emitted=1; }
  fi

  if [ "$need_node" = 1 ]; then
    # The package manager is whichever lockfile is present. Guessing npm where the
    # repo pins pnpm fails with EUSAGE, which reads as a broken gate rather than a
    # wrong one.
    local PM=npm
    [ -f "$repo/yarn.lock" ] && PM=yarn
    [ -f "$repo/pnpm-lock.yaml" ] && PM=pnpm
    local s
    for s in lint typecheck build; do
      if jq -e --arg s "$s" '.scripts[$s] // empty' "$repo/package.json" >/dev/null 2>&1; then
        echo "$PM run $s"; emitted=1
      fi
    done
    # `test` last, with the watch-mode escape: vitest and jest both default to
    # watching, and a gate that never exits hangs the stage instead of failing it.
    if jq -e '.scripts.test // empty' "$repo/package.json" >/dev/null 2>&1; then
      echo "$PM run test -- --run"; emitted=1
    fi
  fi

  if [ "$go" = 1 ] && [ -f "$repo/go.mod" ]; then
    echo "go build ./..."; echo "go vet ./..."; echo "go test ./..."; emitted=1
  fi
  if [ "$rust" = 1 ] && [ -f "$repo/Cargo.toml" ]; then
    echo "cargo clippy -- -D warnings"; echo "cargo test"; emitted=1
  fi

  # The CHANGED script, not a fixed one: reducing every match to a flag meant a
  # change to one script emitted `bash -n` for another — a green result about a
  # file nobody touched.
  local q
  while IFS= read -r q; do
    [ -n "$q" ] || continue
    echo "bash -n '$q'"; emitted=1
  done <<EOF
$sh_paths
EOF

  [ "$emitted" = 1 ]
}

cmd_gates() {
  local slug="${1:-}"; shift || true
  [ -n "$slug" ] || die "usage: flow gates <slug> [--phase <n>]"
  require_manifest "$slug"

  local phase="" baseline=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --phase)    need_value "gates: --phase" "${2:-}"; phase="$2"; shift 2 ;;
      --baseline) baseline=1; shift ;;
      *) die "gates: unknown argument '$1'" ;;
    esac
  done

  local base
  if [ -n "$phase" ]; then base="$(cmd_base "$slug" --phase "$phase")"
  else base="$(cmd_base "$slug")"; fi
  local paths; paths="$(changed_paths "$base")"
  local repo; repo="$(git rev-parse --show-toplevel)"

  # Known-red gates, captured at the base by `--baseline`. Without this an agent
  # cannot tell a regression from a failure that was already there.
  local known; known="$(jq -r '.gate_baseline[]?' "$(manifest "$slug")" 2>/dev/null || true)"
  if [ -n "$known" ] && [ "$baseline" = 0 ]; then
    echo "# BASELINE: these were already red at the base — confirm before chasing:" >&2
    printf '#   %s\n' $known >&2
  fi

  local emitted=0
  if [ -f "$repo/$GATES_CONF" ]; then
    echo "# gates from $GATES_CONF (detection is off while it exists)" >&2
    gates_from_conf "$repo/$GATES_CONF" "$paths" && emitted=1
  else
    gates_detected "$paths" "$repo" && emitted=1
  fi

  # An empty result must be a visible decision, not silence that reads as "passed".
  [ "$emitted" = 1 ] || echo "# no gates apply for this diff"
}

# Run the applicable gates now and record the ones that fail, so later runs can
# tell a regression from a failure that was already there. Run it on a clean tree
# before starting a phase; it writes gate_baseline and prints what it found.
cmd_gates_baseline() {
  local slug="${1:-}"; shift || true
  [ -n "$slug" ] || die "usage: flow gates <slug> --baseline"
  require_manifest "$slug"

  local cmds red=""
  cmds="$(cmd_gates "$slug" "$@" --baseline 2>/dev/null)"
  local c
  while IFS= read -r c; do
    case "$c" in ''|'#'*) continue ;; esac
    if ! ( eval "$c" ) >/dev/null 2>&1; then
      echo "  RED  $c" >&2
      red="$red$c
"
    else
      echo "  ok   $c" >&2
    fi
  done <<EOF
$cmds
EOF

  local f; f="$(manifest "$slug")"
  take_lock "$(slug_dir "$slug")"
  printf '%s' "$red" | jq -R -s '[ split("\n")[] | select(length > 0) ]' \
    | jq --slurpfile b /dev/stdin '.gate_baseline = $b[0]' "$f" | write_json "$f"
  release_lock
  jq -r '"recorded \(.gate_baseline | length) known-red gate(s)"' "$f"
}

# Dispatched before the plans root is resolved. Neither of these needs one, and
# resolving eagerly meant `flow help` outside a git repo died with "not inside a
# git repository" — the least useful possible answer to a request for the usage
# text, and the first thing anyone runs after installing.
case "${1:-}" in
  ''|-h|--help|help)
    # Driven off the `set -euo pipefail` line rather than a magic range, so the
    # header can grow without truncating the usage block mid-sentence.
    sed -n '2,/^set -euo pipefail$/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
    exit 0 ;;
  sol) shift; exec "$(self_dir)/sol.sh" "$@" ;;
esac

PLANS_ROOT="$(resolve_plans_root)"

case "${1:-}" in
  init)     shift; cmd_init "$@" ;;
  adopt)    shift; cmd_adopt "$@" ;;
  resolve)  shift; cmd_resolve "$@" ;;
  get)      shift; cmd_get "$@" ;;
  set)      shift; cmd_set "$@" ;;
  phase)    shift; cmd_phase "$@" ;;
  artifact) shift; cmd_artifact "$@" ;;
  base)     shift; cmd_base "$@" ;;
  check)    shift; cmd_check "$@" ;;
  next)     shift; cmd_next "$@" ;;
  round)    shift; cmd_round "$@" ;;
  resync)   shift; cmd_resync "$@" ;;
  gates)
    shift
    case " $* " in
      *" --baseline "*)
        set -- $(printf '%s\n' "$@" | grep -v -- '--baseline')
        cmd_gates_baseline "$@" ;;
      *) cmd_gates "$@" ;;
    esac ;;
  root)     printf '%s\n' "$PLANS_ROOT" ;;
  *) die "unknown subcommand '$1' (try: flow help)" ;;
esac
