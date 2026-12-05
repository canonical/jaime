#!/usr/bin/env bash
# Off-camera preparation for the Jaime demo (demo.sh). Safe to re-run.
set -euo pipefail
MODEL=data
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)

for tool in juju jq asciinema byobu-tmux; do
  command -v "$tool" >/dev/null || { echo "missing: $tool"; exit 1; }
done
if byobu-tmux -L jaime-demo has-session -t demo 2>/dev/null; then
  echo "a demo session is still running; remove it with: byobu-tmux -L jaime-demo kill-server"; exit 1
fi
[[ -n "${OPENROUTER_API_KEY:-}" ]] || { echo "OPENROUTER_API_KEY is not set"; exit 1; }

interval=$(juju model-config -m "$MODEL" update-status-hook-interval)
[[ "$interval" == "1m" ]] || { echo "update-status-hook-interval is $interval, expected 1m"; exit 1; }

pg=$(juju status -m "$MODEL" --format=json \
  | jq -r '.applications.postgresql.units["postgresql/0"]["workload-status"].current')
[[ "$pg" == "active" ]] || { echo "postgresql/0 is '$pg', expected active"; exit 1; }

if juju status -m "$MODEL" --format=json | jq -e '.applications.jaime' >/dev/null; then
  echo "jaime is already deployed; start from a clean model"; exit 1
fi

# demo.sh creates the token secret on camera; it must not exist yet.
if juju show-secret -m "$MODEL" jaime-token >/dev/null 2>&1; then
  echo "secret jaime-token already exists; start from a clean model"; exit 1
fi

echo "Ready to record:  $SCRIPT_DIR/demo-byobu.sh"
echo "   (single pane:  asciinema rec demo.cast --idle-time-limit 2 -c $SCRIPT_DIR/demo.sh)"
