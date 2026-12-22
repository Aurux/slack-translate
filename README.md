# slack-translate

Shows English translations of Russian messages in the Slack desktop app
(Flatpak, Linux). No clicking needed. Slack's own files are not modified.

```
slack_translate.py starts Slack with --remote-debugging-pipe (no network port)

Slack page (inject.js)                     slack_translate.py
  MutationObserver finds Cyrillic text
  __translate({id, text})  -- CDP pipe --> disk cache / DeepL
  shows "[EN] ..." in its place <--------- Runtime.evaluate(deliver)
```

## Setup

Requires Python 3.11+, `httpx` and `websockets`, Slack from Flathub
(`com.slack.Slack`), and a DeepL API key (the Free plan is enough).

1. Put your DeepL API key where the translator can read it, without it
   showing on screen or in shell history:

   ```sh
   mkdir -p ~/.config/slack-translate && chmod 700 ~/.config/slack-translate
   read -rsp 'DeepL key: ' k && printf 'DEEPL_AUTH_KEY=%s\n' "$k" > ~/.config/slack-translate/env && chmod 600 ~/.config/slack-translate/env; unset k; echo
   ```

2. Make the normal Slack icon, `slack://` links and login autostart go through
   the translator:

   ```sh
   mkdir -p ~/.local/share/applications ~/.config/autostart
   cp contrib/com.slack.Slack.desktop ~/.local/share/applications/
   cp contrib/com.slack.Slack.desktop ~/.config/autostart/
   xdg-mime default com.slack.Slack.desktop x-scheme-handler/slack
   ```

   Both entries point at this folder (`~/Projects/slack_translate`). Edit the
   `Exec=` line if you keep it somewhere else.

3. Quit Slack fully, including the tray icon (`flatpak kill com.slack.Slack`),
   then start it from the app menu as usual.
4. **First time only:** sign in to your workspaces. Slack refuses debugging on
   its default profile, so the translated Slack has its own profile at
   `~/.var/app/com.slack.Slack/config/Slack-translate`. Your normal profile is
   left as it was.

The copy in `~/.local/share/applications` takes priority over the Flatpak's
entry and survives Slack updates. To go back to stock Slack, delete both copies
(the original autostart entry is saved in `backup/`).

If you toggle Slack's own "Launch at login" setting, Slack rewrites
`~/.config/autostart/com.slack.Slack.desktop` to start Slack directly. Copy
the file from `contrib/` back if that happens.

## How it runs

- The launcher (`slack-with-translate.sh`) starts the translator, and the
  translator starts Slack. They share a private pipe, and **when one exits the
  other does too**: quitting Slack stops the translator, and if the translator
  crashes Slack closes. Start Slack again from the app menu.
- If Slack is already running, launching again (or opening a `slack://` link)
  just hands the link to the running Slack.
- Logs: `journalctl --user -t slack-translate`. They show connections and
  errors, never message text.
- After changing `config.toml` or the code, quit and restart Slack.

## Use

- Messages that contain Cyrillic show an `[EN]` translation in their place.
  The Russian original is collapsed: click "show original ▸" to open it.
  Everything else is left alone.
- **Ctrl+Alt+T** shows or hides all translations. Originals come back while
  translations are hidden.
- Links, @mentions, #channels, code and emoji in a translation are copies of
  Slack's own, so they look and work the same.
- If a translation fails, an italic "translation failed" marker appears (hover
  it to see why) and it is retried after 2 minutes. While DeepL or Google is
  rate-limiting, translations pause and resume by themselves.

Settings are in `config.toml`: backend, label, layout (`position`,
`collapse_original`), disk cache, channels to skip (by channel ID), toggle key
and the Slack command and profile.

## Privacy and security

- **Where message text goes:** the text of every message containing Cyrillic
  (with code, links and mentions removed) is sent to the configured backend:
  the **DeepL API** (default), or Google's **unofficial**
  `translate.googleapis.com` endpoint (no key, but Google blocks it for
  "unusual traffic" after bursts of requests). Nothing is sent for messages
  with no Cyrillic.
- **Debug access to Slack:** the translator controls Slack through
  `--remote-debugging-pipe`, which only it can use. **No network port is
  opened**, so other programs, sandboxed apps and other users on the machine
  cannot reach the Slack session through it. (Malware already running as you
  can still read Slack's files directly; this does not change that.)
- **Disk cache:** English translations are kept in
  `~/.cache/slack-translate/cache.sqlite` (owner-only, up to about 1 GB, least
  recently used dropped first) so restarts don't use API characters again. The
  Russian source text is stored only as a SHA-256 hash. Delete the folder to
  clear it, or set `disk_cache = false`.
- The translator does not read, log or store Slack tokens, cookies or local
  storage. Message text is never logged. The DeepL key is read from the
  environment and never sent anywhere but DeepL.

## Development

`./slack_translate.py --debug-port` uses a localhost debug port instead of the
pipe. It starts Slack with the port if it isn't running, and Slack keeps
running when the translator exits, so you can restart the translator after
each change without restarting Slack. Load the DeepL key first:
`set -a; . ~/.config/slack-translate/env; set +a`.

**While the port is open, any local program can take full control of your
Slack session** (read every message, act as you, read session tokens). It is
bound to 127.0.0.1 only; never change that or forward the port. Quit Slack and
start it normally when you're done.

Slack's DOM selectors all live in the `SEL` object at the top of `inject.js`.
To inspect the live page in port mode, open `chrome://inspect` in Chromium.
