#!/bin/bash
# Start Slack (Flatpak) with its own profile and the debug port on 127.0.0.1.
# The translator (slack_translate.py or the systemd user service) attaches to it.
#
# Slack 4.53+ refuses remote debugging on the default profile, so this uses a
# separate one. Sign in to it once; it stays signed in.
set -euo pipefail
PORT="${SLACK_TRANSLATE_PORT:-9222}"
PROFILE="$HOME/.var/app/com.slack.Slack/config/Slack-translate"
mkdir -p "$PROFILE"

if pgrep -f 'com.slack.Slack' >/dev/null && ! curl -sf "http://127.0.0.1:$PORT/json/version" >/dev/null; then
  echo "Slack is already running without the debug port. Quit it (tray icon too) and run this again," >&2
  echo "or: flatpak kill com.slack.Slack" >&2
  exit 1
fi

exec flatpak run com.slack.Slack \
  --user-data-dir="$PROFILE" \
  --remote-debugging-port="$PORT" \
  --remote-debugging-address=127.0.0.1 "$@"
