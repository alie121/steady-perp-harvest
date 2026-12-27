#!/usr/bin/env bash
# Lightweight watchdog for the Steady Perp Harvest bot.
# Run every 2 minutes from a hook/cron. It self-heals silently: reinstalls
# the systemd unit if a VM replacement removed it, restarts a dead service,
# and only prints an ALERT line (which the hook uses to wake an agent) when
# the restart itself fails or the bot log shows a fresh ERROR. It never
# reads or prints the API key.
set -u
BASE="$HOME/workspace/makefun/predicted-perps-week-01"
UNIT="steady-perp-harvest.service"
DEADLINE_EPOCH=1798933680  # 2027-01-02T23:48:00Z, race deadline
now=$(date +%s)
if [ "$now" -gt $((DEADLINE_EPOCH + 3600)) ]; then
  echo "race over; watchdog idle"
  exit 0
fi
if ! systemctl cat "$UNIT" >/dev/null 2>&1; then
  sudo cp "$BASE/repo/ops/$UNIT" "/etc/systemd/system/$UNIT" 2>/dev/null \
    || cp "$BASE/repo/ops/$UNIT" "/etc/systemd/system/$UNIT"
  systemctl daemon-reload
  echo "reinstalled $UNIT"
fi
if ! systemctl is-active --quiet "$UNIT"; then
  systemctl start "$UNIT" || sudo systemctl start "$UNIT"
  sleep 5
  if systemctl is-active --quiet "$UNIT"; then
    echo "restarted $UNIT"
  else
    echo "ALERT: $UNIT failed to start"
    exit 1
  fi
fi
# Fresh bot errors in the last 3 minutes are worth waking an agent for.
if [ -f "$BASE/bot.log" ] && [ -n "$(find "$BASE/bot.log" -mmin -3)" ]; then
  if tail -n 20 "$BASE/bot.log" | grep -q "ERROR"; then
    echo "ALERT: fresh ERROR in bot.log"
    tail -n 5 "$BASE/bot.log" | grep "ERROR" | tail -n 2
    exit 1
  fi
fi
echo "ok"
