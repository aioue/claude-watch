#!/bin/sh
# Render the --demo view to docs/screenshot.html: run it in a detached tmux pane of a fixed size,
# capture the pane with its colours, and convert the escapes to HTML. Turning the HTML into
# docs/screenshot.png is a separate step. Needs tmux.
set -eu
cd "$(dirname "$0")/.."
session="claude-watch-shot-$$"
raw="$(mktemp)"
trap 'tmux kill-session -t "$session" 2>/dev/null || true; rm -f "$raw"' EXIT
# 120x40 is wide enough for every column and tall enough for the whole frame.
tmux new-session -d -s "$session" -x 120 -y 40 \
  "PYTHONPATH=src COLORTERM=truecolor python3 -m claude_watch --demo --watch 30"
sleep 2
tmux capture-pane -t "$session" -p -e >"$raw"
python3 scripts/ansi2html.py "$raw" docs/screenshot.html
echo "wrote docs/screenshot.html"
