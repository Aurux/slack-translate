#!/bin/bash
# Start Slack with translation: used by the Slack menu entry, slack:// links
# and login autostart. The translator starts Slack itself and talks to it over
# a private pipe (no debug port), so it lives exactly as long as Slack does.
# If Slack is already running, the translator passes any link to it and exits.
#
# It runs as a transient systemd user unit so its log goes to the journal:
#   journalctl --user -t slack-translate
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
ENV_FILE="$HOME/.config/slack-translate/env"

if command -v systemd-run >/dev/null; then
  setenv=()
  for v in WAYLAND_DISPLAY DISPLAY XDG_SESSION_TYPE XDG_CURRENT_DESKTOP DBUS_SESSION_BUS_ADDRESS; do
    [ -n "${!v:-}" ] && setenv+=(-E "$v")
  done
  exec systemd-run --user --collect --quiet \
    -p SyslogIdentifier=slack-translate -p "EnvironmentFile=-$ENV_FILE" "${setenv[@]}" \
    /usr/bin/python3 "$DIR/slack_translate.py" "$@"
fi

# No systemd: run directly.
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
exec /usr/bin/python3 "$DIR/slack_translate.py" "$@"
