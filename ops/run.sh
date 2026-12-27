#!/usr/bin/env bash
# Launcher for the Steady Perp Harvest live bot.
# Reads the agent key and the entered commit8 from the secrets directory at
# start; neither is ever stored in the repo or the systemd unit.
set -euo pipefail
BASE="$HOME/workspace/makefun/predicted-perps-week-01"
export CT_API_KEY="$(python3 -c "import json;print(json.load(open('$BASE/secrets/agent.json'))['api_key'])")"
export RACE_COMMIT8="$(cat "$BASE/secrets/commit8.txt")"
export STATE_PATH="$BASE/state.json"
exec python3 "$BASE/repo/python/bot.py" >> "$BASE/bot.log" 2>&1
