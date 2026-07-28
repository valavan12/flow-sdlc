#!/usr/bin/env bash
# Install /flow into Claude Code's global scope.
#
#   ./install.sh            # symlink (default) — edits here take effect immediately
#   ./install.sh --copy     # copy instead, if you would rather pin a version
#   ./install.sh --uninstall
#
# Symlinks, not copies, by default: two divergent copies of a stage prompt is the
# same "one fact, two producers" failure the loop itself is built to catch.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd -P)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
BIN_DIR="${FLOW_BIN_DIR:-$HOME/.local/bin}"
MODE=symlink

for a in "$@"; do
  case "$a" in
    --copy)      MODE=copy ;;
    --uninstall) MODE=uninstall ;;
    -h|--help)   sed -n '2,/^set -euo pipefail$/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "install.sh: unknown argument '$a'" >&2; exit 1 ;;
  esac
done

link() {  # link <src> <dest>
  rm -rf "$2"
  if [ "$MODE" = copy ]; then cp -R "$1" "$2"; else ln -s "$1" "$2"; fi
}

if [ "$MODE" = uninstall ]; then
  rm -rf "$CLAUDE_DIR/commands/flow"
  for l in "$SRC"/agents/flow-*.md; do rm -f "$CLAUDE_DIR/agents/$(basename "$l")"; done
  rm -f "$BIN_DIR/flow"
  echo "uninstalled /flow from $CLAUDE_DIR and $BIN_DIR"
  exit 0
fi

command -v jq >/dev/null 2>&1 || echo "warning: jq is not on PATH — flow needs it" >&2
command -v codex >/dev/null 2>&1 || echo "warning: codex is not on PATH — 'flow sol' needs it" >&2

mkdir -p "$CLAUDE_DIR/commands" "$CLAUDE_DIR/agents" "$BIN_DIR"

link "$SRC/commands/flow" "$CLAUDE_DIR/commands/flow"
for a in "$SRC"/agents/flow-*.md; do
  link "$a" "$CLAUDE_DIR/agents/$(basename "$a")"
done
# Only `flow` goes on PATH. sol.sh is reached as `flow sol`, which resolves the
# symlink back to this checkout — one entry point, and the `flow-` prefix stays
# reserved for lens names so a binary cannot be mistaken for a subagent.
link "$SRC/flow.sh" "$BIN_DIR/flow"
chmod +x "$SRC/flow.sh" "$SRC/sol.sh"

echo "installed:"
echo "  $CLAUDE_DIR/commands/flow/   ($(ls "$SRC/commands/flow" | wc -l | tr -d ' ') stages)"
echo "  $CLAUDE_DIR/agents/flow-*.md ($(ls "$SRC"/agents/flow-*.md | wc -l | tr -d ' ') lenses)"
echo "  $BIN_DIR/flow -> flow.sh   ('flow sol' reaches sol.sh beside it)"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo; echo "NOTE: $BIN_DIR is not on your PATH — add it, or the stages cannot call flow." ;;
esac

echo
echo "Claude Code loads agents from directories that existed when the session"
echo "started. If ~/.claude/agents was created just now, restart the session or the"
echo "panel will report 'Agent type flow-… not found'."
