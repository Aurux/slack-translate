# slack-translate

Shows translations of Slack messages in the Slack desktop app, on macOS and
Linux: Russian messages in English, or English messages in Russian (each
person chooses). No clicking needed. Slack's own files are not modified.

```
slack_translate.py starts Slack with --remote-debugging-pipe (no network port)

Slack page (inject.js)                     slack_translate.py
  MutationObserver finds messages to translate
  __translate({id, text})  -- CDP pipe --> disk cache / DeepL (Google if over quota)
  shows "[EN] ..." in its place <--------- Runtime.evaluate(deliver)
```

## Install

You need Slack from slack.com (on a Mac, **not** the Mac App Store version)
or from Flathub on Linux, and a free DeepL API key:
<https://www.deepl.com/pro-api> → "DeepL API Free" (no card needed).

The Free plan allows 500,000 characters a month per person. Every
translation is saved on your computer (see [Use](#use)), so each message
uses characters only once, but a busy Russian workspace can still use that
up before the month ends. When it does, translation carries on through
Google's free translation endpoint, and DeepL takes over again once your
quota resets (see [Use](#use) and
[Privacy and security](#privacy-and-security)).

1. Get this folder (clone it, or download and unzip it), open a terminal in
   it, and run:

   ```sh
   ./install.sh
   ```

   It asks which way to translate and for your DeepL key, and checks the key.
   It installs into `~/.local/share/slack-translate` with its own private
   Python (via [uv](https://docs.astral.sh/uv/), which it offers to install),
   so nothing else on your machine changes. You can delete the downloaded
   folder afterwards.

2. Quit Slack completely (Mac: ⌘Q; Linux: `flatpak kill com.slack.Slack`).

3. Start Slack the new way:
   - **macOS:** open **Slack Translate** (Spotlight, Launchpad or
     `~/Applications`). Drag it to the Dock in place of the normal Slack icon.
     The normal Slack icon still starts Slack *without* translation.
   - **Linux:** start Slack from the app menu as usual (the installer took
     over its menu entry, `slack://` links and login autostart).

4. **First time only:** sign in to your workspaces again. Slack refuses
   debugging on its normal profile, so the translated Slack has its own
   profile. Your normal one is left as it was.

To change direction or DeepL key, update to a newer copy, or repair after
Slack's "launch at login" setting changed things: run `install.sh` again
(from a new copy, or `~/.local/share/slack-translate/install.sh`). To remove
everything: `~/.local/share/slack-translate/install.sh --uninstall`.

### macOS notes

- **Slack updates:** when Slack updates itself it restarts *without*
  translation (its updater drops the launch options). You get a notification;
  quit Slack and open Slack Translate again.
- **Login:** the installer can add a login item that opens Slack Translate.
  If Slack itself is also in System Settings → General → Login Items, remove
  it there, or it starts first without translation.
- **Huddles:** Slack is started by the Slack Translate app, so macOS may ask
  for microphone/camera/screen access in *that* app's name. Allow it.
- `slack://` links open in whichever Slack is running.

## How it runs

- The launcher (`slack-with-translate.sh`) starts the translator, and the
  translator starts Slack. They share a private pipe, and **when one exits the
  other does too**: quitting Slack stops the translator, and if the translator
  crashes Slack closes. Start Slack again from the app menu.
- If Slack is already running, launching again (or opening a `slack://` link)
  just hands the link to the running Slack.
- Logs: Linux `journalctl --user -t slack-translate`, macOS
  `~/Library/Logs/slack-translate.log`. They show connections and errors,
  never message text.
- Settings: `~/.config/slack-translate/config.toml` (yours; the installer
  writes your direction there) on top of the defaults in the installed
  `config.toml`, which lists every option. Quit and restart Slack after
  changing either.

## Use

- **Russian → English** (`direction = "ru-en"`): messages that contain
  Cyrillic show an `[EN]` translation in their place.
- **English → Russian** (`direction = "en-ru"`): messages that are mostly
  Latin letters (at least three) show a `[RU]` translation. Code is never
  translated in this direction.
- The original is collapsed: click "show original ▸" to open it. Everything
  else is left alone.
- **Ctrl+Alt+T** (Mac: **Ctrl+Option+T**) shows or hides all translations.
  Originals come back while translations are hidden.
- Links, @mentions, #channels, code and emoji in a translation are copies of
  Slack's own, so they look and work the same.
- **Translations are saved on your computer** in a small database
  (`~/.cache/slack-translate/cache.sqlite`), so a message is sent for
  translation only once. Scrolling back, switching channels or restarting
  Slack uses no DeepL characters for messages already translated. Expect
  higher use in your first days, while the history you scroll through is
  translated for the first time. It holds up to about 1 GB and drops the
  oldest unused entries past that (`disk_cache_max_mb`). To clear it, quit
  Slack and delete `~/.cache/slack-translate`. See
  [Privacy and security](#privacy-and-security) for what it stores.
- **When the DeepL monthly quota runs out**, translation switches to Google's
  free endpoint by itself, with nothing for you to do. DeepL is tried again
  every hour and takes over as soon as your quota resets. While on Google:
  - message text goes to Google instead of DeepL;
  - wording may differ a little from DeepL's;
  - Google blocks bursts of requests now and then, so translations may pause
    for a few minutes and then resume by themselves.

  Translations already made stay cached either way. To turn the fallback
  off, put `fallback = ""` in `~/.config/slack-translate/config.toml`:
  messages then stay untranslated until the quota resets.
- **If a translation fails** (both services down, say), the message just shows
  as normal, untranslated, and it is retried after 2 minutes. The reason is
  in the log. While DeepL or Google is rate-limiting, translations pause and
  resume by themselves.

Other settings: label, layout (`position`, `collapse_original`), disk cache,
channels to skip (by channel ID), toggle key, and the Slack command and
profile (found automatically).

## Privacy and security

- **Where message text goes:** the text of every message in the source
  language (with links and mentions removed) is sent to the configured
  backend: the **DeepL API** (default), or Google's **unofficial**
  `translate.googleapis.com` endpoint (no key, but Google blocks it for
  "unusual traffic" after bursts of requests). With the default
  `fallback = "google"`, text goes to **Google** instead while your DeepL
  quota is used up. Nothing is sent for other messages.
- **Debug access to Slack:** the translator controls Slack through
  `--remote-debugging-pipe`, which only it can use. **No network port is
  opened**, so other programs, sandboxed apps and other users on the machine
  cannot reach the Slack session through it. (Malware already running as you
  can still read Slack's files directly; this does not change that.)
- **Disk cache:** translations are kept in
  `~/.cache/slack-translate/cache.sqlite` (owner-only, up to about 1 GB, least
  recently used dropped first) so restarts don't use API characters again. The
  original text is stored only as a SHA-256 hash. Delete the folder to
  clear it, or set `disk_cache = false`.
- The translator does not read, log or store Slack tokens, cookies or local
  storage. Message text is never logged. The DeepL key is kept in
  `~/.config/slack-translate/env` (owner-only), read from the environment and
  never sent anywhere but DeepL.

## Development

`./slack_translate.py --debug-port` uses a localhost debug port instead of the
pipe. It starts Slack with the port if it isn't running, and Slack keeps
running when the translator exits, so you can restart the translator after
each change without restarting Slack. Run it with the installed Python
(`~/.local/share/slack-translate/.venv/bin/python`) or any Python 3.11+ with
`httpx` and `websockets`. Load the DeepL key first:
`set -a; . ~/.config/slack-translate/env; set +a`.

**While the port is open, any local program can take full control of your
Slack session** (read every message, act as you, read session tokens). It is
bound to 127.0.0.1 only; never change that or forward the port. Quit Slack and
start it normally when you're done.

Slack's DOM selectors all live in the `SEL` object at the top of `inject.js`.
To inspect the live page in port mode, open `chrome://inspect` in Chromium.
