#!/bin/bash
# Install, update or remove slack-translate (macOS and Linux).
#
#   ./install.sh               install, or update to this copy (settings kept)
#   ./install.sh --uninstall   remove it
#
# Installs into ~/.local/share/slack-translate with its own Python (via uv),
# asks for your DeepL key and which way to translate, and makes Slack start
# through the translator. Runs on the bash 3.2 that ships with macOS.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd -P)"
DEST="$HOME/.local/share/slack-translate"
CONF="$HOME/.config/slack-translate"
FILES="slack_translate.py inject.js config.toml slack-with-translate.sh requirements.txt install.sh README.md"
OS="$(uname -s)"
MAC_APP="$HOME/Applications/Slack Translate.app"
MAC_AGENT="$HOME/Library/LaunchAgents/local.slack-translate.plist"
SLACK_APP="/Applications/Slack.app"
LINUX_APPS="$HOME/.local/share/applications"
LINUX_AUTOSTART="$HOME/.config/autostart"

say()  { printf '%s\n' "$*"; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\n\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }
# ask "question" default(y/n) -> exit status 0 for yes
ask() {
  local hint=" [Y/n]" reply
  [ "$2" = n ] && hint=" [y/N]"
  read -r -p "$1$hint " reply </dev/tty || reply=""
  [ -z "$reply" ] && reply="$2"
  case "$reply" in [Yy]*) return 0 ;; *) return 1 ;; esac
}
ours() { [ -f "$1" ] && grep -q "slack-with-translate.sh" "$1"; }

case "$OS" in Darwin|Linux) ;; *) die "only macOS and Linux are supported" ;; esac

# Linux: which Slack is installed. Flathub is preferred, like the translator.
linux_slack() {
  if command -v flatpak >/dev/null && flatpak info com.slack.Slack >/dev/null 2>&1; then
    echo flatpak
  elif command -v slack >/dev/null; then
    echo native
  else
    echo none
  fi
}
linux_desktop_name() {
  if [ "$(linux_slack)" = native ]; then echo slack-translate.desktop; else echo com.slack.Slack.desktop; fi
}

# ---------------------------------------------------------------- uninstall

if [ "${1:-}" = "--uninstall" ]; then
  step "Removing slack-translate"
  if [ "$OS" = Darwin ]; then
    rm -f "$MAC_AGENT"
    rm -rf "$MAC_APP"
  else
    for name in com.slack.Slack.desktop slack-translate.desktop; do
      ours "$LINUX_APPS/$name" && rm -f "$LINUX_APPS/$name"
      ours "$LINUX_AUTOSTART/$name" && rm -f "$LINUX_AUTOSTART/$name"
    done
    for f in "$DEST"/backup/autostart-*.desktop; do
      [ -f "$f" ] || continue
      cp "$f" "$LINUX_AUTOSTART/$(basename "$f" | sed 's/^autostart-//')"
      say "Restored Slack's own login entry."
    done
    command -v update-desktop-database >/dev/null && update-desktop-database "$LINUX_APPS" 2>/dev/null || true
  fi
  rm -rf "$DEST"
  if ask "Also delete your settings, DeepL key and translation cache?" n; then
    rm -rf "$CONF" "$HOME/.cache/slack-translate"
  fi
  if [ "$OS" = Darwin ]; then prof="$HOME/Library/Application Support/Slack-translate"
  elif [ "$(linux_slack)" = native ]; then prof="$HOME/.config/Slack-translate"
  else prof="$HOME/.var/app/com.slack.Slack/config/Slack-translate"; fi
  if [ -d "$prof" ] && ask "Also delete the separate Slack sign-in used for translation ($prof)?" n; then
    rm -rf "$prof"
  fi
  step "Done. Quit Slack and start it as usual: it runs without translation now."
  exit 0
fi

# ------------------------------------------------------------------ install

[ -t 0 ] || die "run this in a terminal: it asks a few questions"
for f in $FILES; do [ -f "$SRC/$f" ] || die "$f is missing next to install.sh"; done

step "Checking Slack"
if [ "$OS" = Darwin ]; then
  [ -d "$SLACK_APP" ] || die "Slack is not in /Applications. Install it from https://slack.com/downloads/mac and run this again."
  if [ -d "$SLACK_APP/Contents/_MASReceipt" ]; then
    die "this is the Mac App Store Slack, which is sandboxed and can't be used.
Delete it, install Slack from https://slack.com/downloads/mac instead, and run this again."
  fi
  say "Found $SLACK_APP"
else
  case "$(linux_slack)" in
    flatpak) say "Found Slack from Flathub (com.slack.Slack)" ;;
    native)  say "Found Slack at $(command -v slack)" ;;
    *) die "Slack is not installed. Install it from Flathub (flatpak install flathub com.slack.Slack) and run this again." ;;
  esac
fi

step "Getting uv (installs a private Python for the translator)"
UV="$(command -v uv || true)"
[ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
if [ -z "$UV" ]; then
  say "uv is a Python installer from Astral (https://docs.astral.sh/uv/). It goes in ~/.local/bin."
  ask "Download and install uv now?" y || die "uv is needed. Install it yourself and run this again."
  command -v curl >/dev/null || die "curl is needed to download uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
  UV="$HOME/.local/bin/uv"
  [ -x "$UV" ] || die "uv did not install"
fi
say "Using $UV"

step "Installing into $DEST"
mkdir -p "$DEST"
if [ "$SRC" != "$(cd "$DEST" && pwd -P)" ]; then
  for f in $FILES; do cp "$SRC/$f" "$DEST/$f"; done
fi
chmod +x "$DEST/slack-with-translate.sh" "$DEST/install.sh"
# A downloaded zip marks every file as quarantined on macOS; these are ours now.
[ "$OS" = Darwin ] && xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true
rm -rf "$DEST/.venv"
"$UV" venv --quiet --python 3.12 "$DEST/.venv"
"$UV" pip install --quiet --python "$DEST/.venv/bin/python" -r "$DEST/requirements.txt"
PY="$DEST/.venv/bin/python"
"$PY" -c "import httpx, websockets" || die "the Python libraries did not install"
say "Python and libraries ready."

mkdir -p "$CONF"
chmod 700 "$CONF"
umask 077

step "Which way should messages be translated?"
current=""
[ -f "$CONF/config.toml" ] && current="$(sed -n 's/^direction *= *"\(.*\)".*/\1/p' "$CONF/config.toml" | head -n1)"
say "  1) Russian messages shown in English"
say "  2) English messages shown in Russian"
default=1; [ "$current" = en-ru ] && default=2
read -r -p "Choose 1 or 2 [$default]: " choice </dev/tty || choice=""
case "${choice:-$default}" in 2) direction=en-ru ;; *) direction=ru-en ;; esac
if [ -f "$CONF/config.toml" ]; then
  grep -v '^direction *=' "$CONF/config.toml" > "$CONF/config.toml.new" || true
else
  printf '%s\n' "# Your slack-translate settings. Any key from" \
    "# $DEST/config.toml can go here. Restart Slack after changes." > "$CONF/config.toml.new"
fi
printf 'direction = "%s"\n' "$direction" >> "$CONF/config.toml.new"
mv "$CONF/config.toml.new" "$CONF/config.toml"
say "Saved: $direction"

step "DeepL API key"
# Check a key against DeepL. The key goes to curl on stdin, never as an argument.
check_key() {
  local host=api.deepl.com out code
  case "$1" in *:fx) host=api-free.deepl.com ;; esac
  out="$(printf 'Authorization: DeepL-Auth-Key %s\n' "$1" |
    curl -sS -m 15 -w '\n%{http_code}' -H @- "https://$host/v2/usage" 2>/dev/null)" || return 2
  code="$(printf '%s' "$out" | tail -n1)"
  case "$code" in
    200) printf '%s' "$out" | sed '$d' | "$PY" -c 'import json, sys
d = json.load(sys.stdin)
print("Key works. Used {:,} of {:,} characters this month.".format(
    d["character_count"], d["character_limit"]))' || true
         return 0 ;;
    401|403) return 1 ;;
    *) return 2 ;;
  esac
}
key=""
if [ -f "$CONF/env" ]; then
  key="$(sed -n 's/^DEEPL_AUTH_KEY=//p' "$CONF/env" | head -n1)"
  if [ -n "$key" ] && ! ask "Keep the DeepL key you saved before?" y; then key=""; fi
fi
while [ -z "$key" ]; do
  say "Get a free key at https://www.deepl.com/pro-api (DeepL API Free), then"
  say "copy it from https://www.deepl.com/your-account/keys"
  read -r -s -p "Paste your DeepL key (it won't show): " key </dev/tty || key=""
  echo
  key="$(printf '%s' "$key" | tr -d '[:space:]')"
  [ -z "$key" ] && continue
  if check_key "$key"; then :
  elif [ $? -eq 1 ]; then say "DeepL rejected that key. Try again."; key=""
  else say "Couldn't reach DeepL to check the key; saving it anyway."
  fi
done
printf 'DEEPL_AUTH_KEY=%s\n' "$key" > "$CONF/env"
chmod 600 "$CONF/env"
unset key
say "If your DeepL quota (500,000 characters a month on Free) runs out, Google's"
say "free translation is used until it resets."
umask 022

if [ "$OS" = Darwin ]; then
  step "Making the \"Slack Translate\" app"
  rm -rf "$MAC_APP"
  mkdir -p "$MAC_APP/Contents/MacOS" "$MAC_APP/Contents/Resources"
  icon="$(defaults read "$SLACK_APP/Contents/Info" CFBundleIconFile 2>/dev/null || true)"
  icon="${icon%.icns}"
  if [ -n "$icon" ] && [ -f "$SLACK_APP/Contents/Resources/$icon.icns" ]; then
    cp "$SLACK_APP/Contents/Resources/$icon.icns" "$MAC_APP/Contents/Resources/AppIcon.icns"
  fi
  cat > "$MAC_APP/Contents/MacOS/slack-translate" <<EOF
#!/bin/bash
exec "$DEST/slack-with-translate.sh" "\$@"
EOF
  chmod +x "$MAC_APP/Contents/MacOS/slack-translate"
  # LSUIElement: no Dock icon of its own; Slack shows its usual one.
  # Slack is started from this app, so macOS may ask for microphone and camera
  # access (for huddles) in this app's name.
  cat > "$MAC_APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Slack Translate</string>
  <key>CFBundleDisplayName</key><string>Slack Translate</string>
  <key>CFBundleIdentifier</key><string>local.slack-translate.launcher</string>
  <key>CFBundleExecutable</key><string>slack-translate</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSUIElement</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>Slack huddles and calls use the microphone.</string>
  <key>NSCameraUsageDescription</key><string>Slack huddles and calls use the camera.</string>
</dict>
</plist>
EOF
  say "Made $MAC_APP"

  if ask "Start Slack with translation when you log in?" y; then
    mkdir -p "$(dirname "$MAC_AGENT")"
    cat > "$MAC_AGENT" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.slack-translate</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/open</string><string>$MAC_APP</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
    say "Added a login item. If Slack also opens at login by itself, remove Slack from"
    say "System Settings > General > Login Items, or it starts without translation."
  else
    rm -f "$MAC_AGENT"
  fi

  step "Done"
  say "1. Quit Slack completely (Slack menu > Quit Slack, or Cmd+Q)."
  say "2. Open \"Slack Translate\" from Launchpad, Spotlight or ~/Applications."
  say "   Tip: drag it to the Dock and remove the normal Slack icon from the Dock."
  say "3. First time only: sign in to your workspaces again. The translated Slack"
  say "   uses its own profile; your normal one is left as it was."
  say ""
  say "Toggle translations: Ctrl+Option+T.  Log: ~/Library/Logs/slack-translate.log"
  say "If Slack updates itself it restarts without translation; you'll get a"
  say "notification. Quit it and open \"Slack Translate\" again."
  if ask "Open Slack Translate now? (Quit Slack first.)" n; then open "$MAC_APP"; fi
else
  step "Making Slack start through the translator"
  name="$(linux_desktop_name)"
  mkdir -p "$LINUX_APPS" "$LINUX_AUTOSTART" "$DEST/backup"
  if [ "$name" = com.slack.Slack.desktop ]; then
    title=Slack; icon=com.slack.Slack
  else
    title="Slack (translated)"; icon=slack
  fi
  cat > "$LINUX_APPS/$name" <<EOF
[Desktop Entry]
Name=$title
StartupWMClass=Slack
Comment=Slack Desktop with message translation
GenericName=Slack Client for Linux
Exec="$DEST/slack-with-translate.sh" %U
Icon=$icon
Type=Application
Categories=GNOME;GTK;Network;InstantMessaging;
MimeType=x-scheme-handler/slack;
X-GNOME-UsesNotifications=true
EOF
  # Keep Slack's own login entry (if any) so --uninstall can put it back.
  for f in "$LINUX_AUTOSTART"/com.slack.Slack.desktop "$LINUX_AUTOSTART"/slack.desktop; do
    if [ -f "$f" ] && ! ours "$f"; then
      cp "$f" "$DEST/backup/autostart-$(basename "$f")"
      rm -f "$f"
      say "Moved Slack's own login entry aside (it would start Slack without translation)."
    fi
  done
  if ask "Start Slack with translation when you log in?" y; then
    cp "$LINUX_APPS/$name" "$LINUX_AUTOSTART/$name"
  else
    ours "$LINUX_AUTOSTART/$name" && rm -f "$LINUX_AUTOSTART/$name"
  fi
  command -v xdg-mime >/dev/null && xdg-mime default "$name" x-scheme-handler/slack || true
  command -v update-desktop-database >/dev/null && update-desktop-database "$LINUX_APPS" 2>/dev/null || true

  step "Done"
  if [ "$name" = com.slack.Slack.desktop ]; then
    say "1. Quit Slack completely, including the tray icon: flatpak kill com.slack.Slack"
    say "2. Start Slack from the app menu as usual."
  else
    say "1. Quit Slack completely, including the tray icon."
    say "2. Start \"Slack (translated)\" from the app menu."
  fi
  say "3. First time only: sign in to your workspaces again. The translated Slack"
  say "   uses its own profile; your normal one is left as it was."
  say ""
  say "Toggle translations: Ctrl+Alt+T.  Log: journalctl --user -t slack-translate"
  say "If you turn on Slack's own \"Launch at login\" setting, run this again."
fi
say "Change direction or key later: run $DEST/install.sh again."
