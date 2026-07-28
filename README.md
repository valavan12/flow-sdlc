# flow-sdlc

A phased plan → review → build → review loop for Claude Code, driven by two
models that disagree.

`/flow` splits a goal into phases, has each phase reviewed by **Sol** (a non-Claude
model, via `codex`) *and* a panel of three read-only Claude lenses, then makes you
triage every finding before the next phase starts. State lives in a per-slug
manifest so no stage has to re-derive from prose what another stage already knew.

Extracted from a single project and made repo-agnostic. Nothing here knows about
any one codebase: gates come from your repo, not from this tool.

## Install

```bash
git clone git@github.com:valavan12/flow-sdlc.git
cd flow-sdlc && ./install.sh
```

Symlinks `commands/flow/` and `agents/flow-*.md` into `~/.claude/`, and `flow` into
`~/.local/bin`. `--copy` pins a snapshot instead; `--uninstall` removes it.

**Restart Claude Code afterwards** if `~/.claude/agents/` did not already exist —
agent directories are only scanned at session start, and the panel will otherwise
report `Agent type 'flow-…' not found`.

Requires `jq`, `git`, and `codex` (for the Sol channel).

## The loop

| stage | what it does |
|---|---|
| `/flow:plan <goal>` | writes a phased plan and creates the manifest |
| `/flow:plan-review` | Sol + the panel review the plan |
| `/flow:plan-address` | you accept or reject each finding, plan is updated |
| `/flow:build <n>` | build one phase, run its gates, commit |
| `/flow:code-review <n>` | Sol + the panel review that phase's diff |
| `/flow:code-address <n>` | triage every finding, fix, re-gate, close the round |
| `/flow:go <goal>` | stages 1–3 in one shot, stops before any code is written |

A round is not the end: any accepted fix outside `tests/` opens the next review
round, and the loop escalates to you at `max_rounds` rather than looping forever.

Stages 7–8 (`/flow:verify`, `/flow:ship`), the `/flow:run` orchestrator, and scale
enforcement are **not built** — see [TODO.md](TODO.md), which carries the design,
the constraint that shapes it, and the defects found by using what shipped.

## The review panel

Three lenses run beside Sol, chosen by scale:

| lens | asks |
|---|---|
| `flow-codebase-truth` | is the diff's account of this repository true? |
| `flow-conventions` | does it comply with the rules **this repo** wrote down? |
| `flow-test-quality` | can these tests actually fail? |

They have `Read, Grep, Glob` and nothing else — read-only by tool restriction, not
by instruction. They return their review as text; the stage persists it. A reviewer
that can write is a reviewer that can edit the tree it is reviewing.

The panel supplements Sol, it never replaces it. Sol's value is being a non-Claude
model, and a panel of Claude lenses is a different check, not a better one.

## Gates

`flow gates <slug>` prints the checks that apply to what the diff actually touched —
one command per line, on stdout, for the stage to run as visible calls. Preflight
warnings and known-red baselines go to stderr so stdout stays runnable.

**By default it detects**, from the intersection of what changed and what the repo
is configured for:

| the diff touches | and the repo has | you get |
|---|---|---|
| `*.py` | `pyproject.toml`, `tests/` | `pytest`, plus `ruff`/`mypy` if declared |
| `*.ts`, `*.js`, … | `package.json` | `lint`/`typecheck`/`build`/`test`, only the scripts it declares |
| `*.go` | `go.mod` | `go build`, `go vet`, `go test` |
| `*.rs` | `Cargo.toml` | `cargo clippy`, `cargo test` |
| `*.sh` | — | `bash -n` on **each changed script** |

A `.venv/bin/python` is used when present; the package manager follows the lockfile
(`pnpm-lock.yaml` → pnpm, never a guess).

**Or you declare them.** Create `.flow/gates.conf` and detection turns off entirely:

```
# <path-glob><TAB><command>
src/*		make check
migrations/*	./scripts/verify-migrations.sh
*.proto		buf lint
```

A rule fires when any changed path matches its glob; each command is emitted once,
in file order. Presence of the file *replaces* detection rather than adding to it —
merging would leave you unable to turn a detected gate off, and a gate you cannot
remove is one you will learn to ignore.

Empty result? It says `# no gates apply for this diff` rather than printing nothing.
Silence reads as "passed".

## State

One manifest per slug at `<repo>/.flow/plans/<slug>/flow.json`, holding the base
ref, branch, scale, phases, per-phase round and commits. Reviews, responses and
diffs sit beside it.

Add `.flow/` to your `.gitignore` — it is working state, not source.

The plans root resolves from the git **common** dir, so every worktree of a repo
shares one tree. `FLOW_ROOT` overrides it.

```
flow init|adopt <slug> --base <ref>   create a manifest (adopt = existing plan.md)
flow resolve [slug]                   the slug to act on
flow base <slug> [--phase <n>]        what to diff against
flow check <slug>                     assert branch and base are sound
flow next <slug>                      the next actionable phase
flow phase <slug> <n> [status=…]      read or mutate one phase
flow artifact <slug> <kind> [n] [lens]  the one producer of artifact paths
flow gates <slug> [--phase <n>]       the checks that apply
flow resync <slug>                    re-read plan.md after it changed
flow sol <plan|code> …                hand the work to Sol, the non-Claude channel
```

One binary. `sol` is a subcommand rather than a second `flow-sol` on PATH, because
`flow-*` is the lens namespace — a binary sitting in it reads as a fourth reviewer,
and the test that catches lens typos flagged it as one.

## Origin

Built and hardened inside a working project, where every phase's first commit was
rejected by at least one reviewer. The recurring defect it exists to catch: a fact
with two producers that disagree — a reader shipped before its writer, a test
asserting prose the same commit wrote, a rule citing a line that has moved.
