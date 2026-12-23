#!/bin/bash
# Start Slack with translation: used by the Slack menu entry / launcher app,
# slack:// links and login autostart. The translator starts Slack itself and
# talks to it over a private pipe (no debug port), so it lives exactly as long
# as Slack does. If Slack is already running, the translator passes any link
# to it and exits.
#
# Logs:  Linux: journalctl --user -t slack-translate
#        macOS: ~/Library/Logs/slack-translate.log
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd -P)"
ENV_FILE="$HOME/.config/slack-translate/env"

# install.sh makes a private Python with the libraries in .venv; a source
# checkout without one uses the system Python (which then needs httpx and
# websockets installed).
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

if [ "$(uname -s)" = Darwin ]; then
  if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
  exec "$PY" "$DIR/slack_translate.py" --log-file "$HOME/Library/Logs/slack-translate.log" "$@"
fi

# Linux: run as a transient systemd user unit so the log goes to the journal.
if command -v systemd-run >/dev/null; then
  setenv=()
  for v in WAYLAND_DISPLAY DISPLAY XDG_SESSION_TYPE XDG_CURRENT_DESKTOP DBUS_SESSION_BUS_ADDRESS; do
    [ -n "${!v:-}" ] && setenv+=(-E "$v")
  done
  exec systemd-run --user --collect --quiet \
    -p SyslogIdentifier=slack-translate -p "EnvironmentFile=-$ENV_FILE" "${setenv[@]}" \
    "$PY" "$DIR/slack_translate.py" "$@"
fi

# No systemd: run directly.
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
exec "$PY" "$DIR/slack_translate.py" "$@"
