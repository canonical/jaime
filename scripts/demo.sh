#!/usr/bin/env bash
# Jaime demo: deploy, observe a fault, diagnose, converse, resolve.
# Run scripts/prestage.sh first, then record either:
#   ./scripts/demo-byobu.sh                                          (split screen)
#   asciinema rec demo.cast --idle-time-limit 2 -c ./scripts/demo.sh   (single pane)
#
# DEMO_SHOW_STATUS=0 skips the inline `juju status` calls; demo-byobu.sh sets it
# because the left pane already shows live status.
set -euo pipefail
MODEL=data
export JUJU_MODEL=$MODEL
SHOW_STATUS=${DEMO_SHOW_STATUS:-1}

# The fix applied on camera is the command from the get-suggestion answer
# (SUGGESTED, set by ai()). It is applied without a prompt, but only if it is a
# single command of this exact shape; it is never eval'd.
FIX_PATTERN='^juju config postgresql [a-z0-9-]+=(true|false)$'
SUGGESTED=""
INCIDENT_ID=""

# ---- helpers ---------------------------------------------------------------
# Type a command letter by letter, like a person at the keyboard.
# DEMO_TYPING_DELAY is the average delay per character in ms (0 = print at once).
# The default of 80 ms is sized for a 2x-speed export, where it plays back as
# about 40 ms per character: fast, but still visibly typed.
TYPING_DELAY=${DEMO_TYPING_DELAY:-80}
typed() {
  local text=$1 i d
  printf '\n\033[1;32m$ '
  for (( i = 0; i < ${#text}; i++ )); do
    printf '%s' "${text:i:1}"
    if (( TYPING_DELAY > 0 )); then
      d=$(( TYPING_DELAY / 2 + RANDOM % (TYPING_DELAY + 1) ))   # jitter: 50-150% of the average
      sleep "0.$(printf '%03d' "$d")"
    fi
  done
  printf '\033[0m'
  sleep 0.8            # a short pause before "pressing Enter"
  printf '\n'
}

# Print a command as it would be typed: arguments with spaces keep their quotes.
show() {
  local out="" a
  for a in "$@"; do
    if [[ "$a" == *" "* ]]; then
      if [[ "$a" == *=* ]]; then a="${a%%=*}=\"${a#*=}\""; else a="\"$a\""; fi
    fi
    out+="${out:+ }$a"
  done
  typed "$out"
}
title()  { printf '\n\033[1;36m### %s\033[0m\n' "$*"; sleep 2; }
run()    { show "$@"; "$@"; }
status() { if [[ "$SHOW_STATUS" == 1 ]]; then run juju status; fi; }

wait_for() {  # wait_for "<description>" <timeout-seconds> <command...>
  local desc=$1 timeout=$2; shift 2
  printf '\033[2m... waiting: %s\033[0m\n' "$desc"
  local end=$((SECONDS + timeout))
  until "$@" >/dev/null 2>&1; do
    (( SECONDS > end )) && { echo "TIMEOUT: $desc"; exit 1; }
    sleep 5
  done
}

# Run an AI action and print the answer highlighted: ai <unit> <action> [params...]
ai() {
  show juju run "$@"
  local r cmd
  r=$(juju run "$@" --format=json --wait=5m | jq '.[].results')
  printf '\033[2mincident %s, turn %s\033[0m\n\n' \
    "$(jq -r '."incident-id" // "-"' <<<"$r")" "$(jq -r '."turn-id" // "-"' <<<"$r")"
  printf '\033[1;33m%s\033[0m\n' "$(jq -r '.description // ""' <<<"$r")"
  cmd=$(jq -r '.commands // ""' <<<"$r")
  if [[ -n "$cmd" ]]; then
    printf '\n\033[1;35mSuggested command:\033[0m \033[1m%s\033[0m\n' "$cmd"
  fi
  if [[ "$2" == get-suggestion ]]; then
    SUGGESTED=$cmd
    INCIDENT_ID=$(jq -r '."incident-id" // ""' <<<"$r")
  fi
}

pg_status()     { juju status --format=json | jq -r '.applications.postgresql.units["postgresql/0"]["workload-status"].current'; }
jaime_unit()    { juju status --format=json | jq -r '.applications.postgresql.units["postgresql/0"].subordinates // {} | keys[] | select(startswith("jaime/"))'; }
jaime_message() { juju status --format=json | jq -r --arg u "$(jaime_unit)" '.applications.postgresql.units["postgresql/0"].subordinates[$u]["workload-status"].message // ""'; }

pg_is()           { [[ "$(pg_status)" == "$1" ]]; }
jaime_ready()     { [[ "$(jaime_message)" == Ready:* ]]; }
incident_open()   { [[ "$(jaime_message)" == *"incident open"* ]]; }
incident_closed() { ! incident_open && jaime_ready; }

# ---- 1. existing environment ----------------------------------------------
title "An existing Juju model with PostgreSQL"
status

# ---- 2. deploy Jaime --------------------------------------------------------
title "Store the OpenRouter token as a Juju secret"
# Printed literally so the API key never appears in the recording.
typed 'juju add-secret jaime-token token="$OPENROUTER_API_KEY"'
SECRET_URI=$(juju add-secret jaime-token token="$OPENROUTER_API_KEY")
echo "$SECRET_URI"

title "Deploy Jaime (machine subordinate) in suggest mode"
run juju deploy jaime --channel 0.1/stable \
  --config mode=suggest --config failure-timeout-minutes=1
run juju grant-secret jaime-token jaime
run juju config jaime provider=openrouter api-token="$SECRET_URI"

title "Relate Jaime to PostgreSQL"
run juju relate postgresql jaime
wait_for "Jaime to start monitoring" 600 jaime_ready
UNIT=$(jaime_unit)
status

# ---- 3. break it ------------------------------------------------------------
title "Break PostgreSQL: enable a plugin without its dependency"
run juju config postgresql plugin-address-standardizer-enable=true
wait_for "postgresql/0 to go blocked" 300 pg_is blocked
status

title "Jaime waits out failure-timeout-minutes, collects context, opens an incident"
wait_for "the incident to open" 600 incident_open
status

# ---- 4. diagnose ------------------------------------------------------------
title "Ask Jaime for a diagnosis"
ai "$UNIT" get-suggestion

# ---- 5. conversational mode -------------------------------------------------
title "Conversational mode: follow-up questions on the same incident"
ai "$UNIT" ask \
  question="Why does this plugin need PostGIS, and is enabling it safe on a production database?"

title "The whole conversation is stored on the incident"
show juju run "$UNIT" list-suggestions
juju run "$UNIT" list-suggestions --format=json --wait=2m \
  | jq -r '.[].results.result' | jq '.[] | {turn_id, question, description}'

# ---- 6. resolve -------------------------------------------------------------
if [[ ! "$SUGGESTED" =~ $FIX_PATTERN ]]; then
  printf '\n\033[1;31mThe suggested command is not a single "juju config postgresql <option>=true|false":\033[0m\n%s\n' \
    "${SUGGESTED:-(none)}"
  echo "Not running it. Apply a fix by hand, then re-take."
  exit 1
fi
read -ra FIX <<<"$SUGGESTED"
printf '\n\033[1;35mApplying Jaime'\''s suggested fix:\033[0m \033[1m%s\033[0m\n' "$SUGGESTED"; sleep 3
title "Apply Jaime's suggested fix"
run "${FIX[@]}"
wait_for "postgresql/0 to recover" 600 pg_is active
wait_for "Jaime to close the incident" 600 incident_closed
status

title "Audit trail: the incident opened and closed"
show juju run "$UNIT" list-incidents
juju run "$UNIT" list-incidents --format=json --wait=2m \
  | jq -r '.[].results.result' | jq '.[] | {incident_id, unit, opened_at, closed_at, status}'

# ---- 7. AI usage ------------------------------------------------------------
title "AI usage: tokens and cost across everything Jaime asked the model"
show juju run "$UNIT" show-usage
juju run "$UNIT" show-usage --format=json --wait=2m | jq -r '.[].results.result' | jq

title "AI usage for this incident only"
show juju run "$UNIT" show-usage incident-id="$INCIDENT_ID"
juju run "$UNIT" show-usage incident-id="$INCIDENT_ID" --format=json --wait=2m \
  | jq -r '.[].results.result' | jq

title "Done"
