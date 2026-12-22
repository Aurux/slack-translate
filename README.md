# slack-translate

Shows an English translation under every Russian message in the Slack desktop
app (Flatpak, Linux). No clicking needed. Slack's own files are not modified.

```
Slack page (inject.js)                     slack_translate.py
  MutationObserver finds Cyrillic text
  __translate({id, text})  ----- CDP ----> cache / Google Translate
  shows "[EN] ..." under it <------------- Runtime.evaluate(deliver)
```

## Setup

Requires Python 3.11+, `httpx` and `websockets`, and Slack from Flathub
(`com.slack.Slack`).

1. Quit Slack fully, including the tray icon (`flatpak kill com.slack.Slack`).
2. Start Slack with the debug port: `./slack-with-translate.sh`
3. **First time only:** sign in to your workspaces. Slack 4.53+ refuses remote
   debugging on its default profile, so this Slack uses its own profile at
   `~/.var/app/com.slack.Slack/config/Slack-translate`.
4. Put your DeepL API key where the translator can read it, without it
   showing on screen or in shell history:

   ```sh
   mkdir -p ~/.config/slack-translate && chmod 700 ~/.config/slack-translate
   read -rsp 'DeepL key: ' k && printf 'DEEPL_AUTH_KEY=%s\n' "$k" > ~/.config/slack-translate/env && chmod 600 ~/.config/slack-translate/env; unset k; echo
   ```

   To run it by hand instead of as a service: `set -a; . ~/.config/slack-translate/env; set +a`
5. Start the translator: `./slack_translate.py`. It can start before or after
   Slack, and it reconnects whenever Slack restarts or reloads.

To run it every day:

```sh
mkdir -p ~/.config/systemd/user ~/.local/share/applications
cp contrib/slack-translate.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now slack-translate
# Make the normal Slack icon, slack:// links and login autostart use the launcher
cp contrib/com.slack.Slack.desktop ~/.local/share/applications/
cp contrib/com.slack.Slack.desktop ~/.config/autostart/
xdg-mime default com.slack.Slack.desktop x-scheme-handler/slack
```

The copy in `~/.local/share/applications` takes priority over the Flatpak's
entry and survives Slack updates. To go back to stock Slack, delete both copies
(the original autostart entry is saved in `backup/`).

If you toggle Slack's own "Launch at login" setting, Slack rewrites
`~/.config/autostart/com.slack.Slack.desktop` to start without the debug port.
Copy the file from `contrib/` back if that happens.

## Use

- Messages that contain Cyrillic show an `[EN]` translation in their place.
  The Russian original is collapsed: click "show original ▸" to open it.
  Everything else is left alone.
- **Ctrl+Alt+T** shows or hides all translations. Originals come back while
  translations are hidden.
- `position` and `collapse_original` in `config.toml` change the layout:
  translation above or below the original, and whether the original is collapsed.
- If a translation fails, an italic "translation failed" marker appears. Hover
  it to see why.
- Code blocks, inline code, links, @mentions, #channels and emoji are swapped
  for placeholders before translation and put back unchanged.

Settings are in `config.toml`: label, toggle key, channels to skip (by
channel ID), concurrency and the debug port.

## Privacy and security — read this

- **Where message text goes:** the text of every message containing Cyrillic
  (with code, links and mentions removed) is sent to the configured backend:
  the **DeepL API** (default), or Google's **unofficial**
  `translate.googleapis.com` endpoint. The Google endpoint is undocumented, and
  Google blocks it for "unusual traffic" after bursts of requests. Nothing is
  sent for messages with no Cyrillic.
- **The debug port gives full control of your Slack session.** While Slack
  runs with `--remote-debugging-port`, **any program running as your user on
  this machine** can connect to 127.0.0.1:9222 and read every message, act as
  you in Slack, and read your session tokens. Only run it this way on a machine
  you trust. The port is bound to 127.0.0.1 only. Never change that, and never
  forward the port.
- The translator does not read, log or store Slack tokens, cookies or local
  storage. Message text is never logged. Translations are cached in memory only
  and are lost when it exits.

## When Slack changes

Slack's DOM selectors all live in the `SEL` object at the top of `inject.js`.
To inspect the live page, open `http://127.0.0.1:9222` in Chromium (or
`chrome://inspect`) while Slack runs with the debug port.
