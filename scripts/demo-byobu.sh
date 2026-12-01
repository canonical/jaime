#!/usr/bin/env bash
# Record the Jaime demo in a 50/50 byobu split: live `juju status` on the left,
# scripts/demo.sh on the right. Run scripts/prestage.sh first.
#
# The demo starts by itself once recording begins and applies Jaime's suggested
# fix without a prompt. When it finishes, detach (F6, or the tmux prefix + d)
# to stop the recording.
#
# The recording uses its own tmux server (socket "jaime-demo"), so your everyday
# byobu sessions and settings are untouched; it is removed afterwards so the
# next take starts clean.
set -euo pipefail
MODEL=data
SESSION=demo
CAST=${1:-demo.cast.$(date +%y%m%d%H%M)}
TMUX_CMD="byobu-tmux -L jaime-demo"

cd "$(dirname "$0")/.."

[[ -n "${OPENROUTER_API_KEY:-}" ]] || { echo "OPENROUTER_API_KEY is not set"; exit 1; }
[[ -z "${TMUX:-}" ]] || { echo "run this outside byobu/tmux"; exit 1; }
if $TMUX_CMD has-session -t "$SESSION" 2>/dev/null; then
  echo "a demo session is still running; remove it with: $TMUX_CMD kill-server"; exit 1
fi
[[ ! -e "$CAST" ]] || { echo "$CAST already exists; move it away or pass another file name"; exit 1; }

# Hand the token to the session explicitly; it is never printed.
LEFT=$($TMUX_CMD new-session -d -P -F '#{pane_id}' -s "$SESSION" -c "$PWD" \
  -x "$(tput cols)" -y "$(tput lines)" -e "OPENROUTER_API_KEY=$OPENROUTER_API_KEY")
trap '$TMUX_CMD kill-server 2>/dev/null || true' EXIT

# Don't let tmux use left/right margins (DECLRMM/DECSLRM) to scroll only one
# pane. Terminals handle them, but agg's renderer does not: it scrolls the full
# width and wipes the other pane in the exported GIF/video. Without margins,
# tmux redraws the scrolled pane instead. Must be set before the client attaches.
$TMUX_CMD set -s -a terminal-overrides ',*:Cmg@:Clmg@:Dsmg@:Enmg@'

$TMUX_CMD set -t "$SESSION" status off
# The right pane starts the demo by itself, but only once the recording has
# attached, so the beginning is never missed. When the demo ends the pane drops
# to a shell, so the final output stays on screen until you detach.
START="until $TMUX_CMD list-clients -t $SESSION | grep -q .; do sleep 0.2; done; sleep 1; \
DEMO_SHOW_STATUS=0 ./scripts/demo.sh; exec bash"
RIGHT=$($TMUX_CMD split-window -h -P -F '#{pane_id}' -t "$LEFT" -c "$PWD" -l 50% "bash -c '$START'")
$TMUX_CMD send-keys -t "$LEFT" "clear; juju status -m $MODEL --watch 2s" C-m
$TMUX_CMD select-pane -t "$RIGHT"

asciinema rec "$CAST" -c "$TMUX_CMD attach -t $SESSION"
echo "Saved $CAST. Replay with: asciinema play $CAST"
