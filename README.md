# slack-translate

Shows translations of Slack messages in the Slack desktop app, on macOS and
Linux: Russian messages in English, or English messages in Russian (each
person chooses). No clicking needed. Slack's own files are not modified.

```
slack_translate.py starts Slack with --remote-debugging-pipe (no network port)

Slack page (inject.js)                     slack_translate.py
  MutationObserver finds messages to translate
  __translate({id, text})  -- CDP pipe --> disk cache / local model (Ollama)
  shows "[EN] ..." in its place <--------- Runtime.evaluate(deliver)
```

## Install

You need Slack from slack.com (on a Mac, **not** the Mac App Store version)
or from Flathub on Linux.

Messages are translated by a **language model running on your own computer**
through [Ollama](https://ollama.com), so message text never leaves it. No
account or API key is needed. Install Ollama first:

- **macOS:** download it from <https://ollama.com/download>, move it to
  Applications and open it once. It stays in the menu bar and starts at login.
  Apple Silicon Macs run the model on their built-in GPU, which is quick;
  Intel Macs use the CPU and are much slower.
- **Linux:** see <https://ollama.com/download/linux>, or run it in a
  container (see [Running Ollama on Linux](#running-ollama-on-linux)).

The installer picks the model by your computer's memory: **gemma3:12b**
(about 8 GB download, needs 16 GB of memory or more; translates casual Russian
chat well) or **gemma3:4b** (about 3 GB; faster, rougher). It downloads it for
you. Free online services such as DeepL Free and Google Translate are not used:
they must not see confidential messages.

The installer can also use your organisation's LLM server instead (any
OpenAI-compatible URL, with an API key if it needs one), or DeepL on a paid
plan your organisation has approved.

1. Get this folder (clone it, or download and unzip it), open a terminal in
   it, and run:

   ```sh
   ./install.sh
   ```

   It asks which way to translate and where (on this computer, your
   organisation's LLM server, or DeepL), and checks it works. It installs
   into `~/.local/share/slack-translate` with its own private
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

To change direction or translation service, update to a newer copy, or
repair after Slack's "launch at login" setting changed things: run
`install.sh` again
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

### Running Ollama on Linux

Any Ollama install works. To run it as a rootless Podman container started
at login, without installing anything system-wide, save this as
`~/.config/containers/systemd/ollama.container`, then run
`systemctl --user daemon-reload && systemctl --user start ollama`:

```ini
[Container]
ContainerName=ollama
Image=docker.io/ollama/ollama
# Only this computer can reach it.
PublishPort=127.0.0.1:11434:11434
Volume=ollama:/root/.ollama
# AMD/Intel graphics built into the processor (Radeon 780M and the like):
# about 2.5x faster than the CPU alone. Leave these four lines out to use
# the CPU only.
AddDevice=/dev/dri
GroupAdd=keep-groups
Environment=OLLAMA_VULKAN=1
Environment=OLLAMA_IGPU_ENABLE=1

[Service]
Restart=on-failure

[Install]
WantedBy=default.target
```

On a Ryzen 7 7840U laptop, gemma3:12b takes about 4 s per message on the
built-in graphics and about 10 s on the CPU alone.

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
- Settings are read from three files, later ones winning: the defaults in
  the installed `config.toml` (which lists every option), then
  `~/.config/slack-translate/install.toml` (your answers to `install.sh`,
  rewritten each time it runs), then `~/.config/slack-translate/config.toml`
  (yours; the installer never changes it). Quit and restart Slack after
  changing them.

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
  Slack translates nothing again. Expect your first hours to be busier,
  while the history you scroll through is translated for the first time:
  with a local model, older channels fill in a message every few seconds. It holds up to about 1 GB and drops the
  oldest unused entries past that (`disk_cache_max_mb`). To clear it, quit
  Slack and delete `~/.cache/slack-translate`. See
  [Privacy and security](#privacy-and-security) for what it stores.
- **Speed:** with the local model, a new message gets its translation a few
  seconds after it arrives (Apple Silicon or a GPU: faster; CPU only:
  slower). The model is unloaded after 5 idle minutes, so the first message
  after a break takes a few seconds longer.
- **If a translation fails** (Ollama not running, the server down), the
  message just shows as normal, untranslated, and it is retried after 2
  minutes. The reason is in the log. Nothing is sent anywhere else instead.
  If a server says it is busy, translations pause and resume by themselves.

Other settings: the model (`[llm] model`), label, layout (`position`, `collapse_original`), disk cache,
channels to skip (by channel ID), toggle key, and the Slack command and
profile (found automatically).

## Privacy and security

- **Where message text goes:** the text of every message in the source
  language (with links and mentions removed) goes to the model server in
  `[llm] url`. By default that is **Ollama on your own computer**
  (`127.0.0.1`), so it never leaves it. Nothing is sent for other messages.
  - If you chose your organisation's LLM server, text goes to that server.
  - If you chose DeepL (`backend = "deepl"`), text goes to DeepL. Use only a
    paid plan your organisation has approved.
  - The code still supports Google's free, unofficial endpoint
    (`backend` or `fallback = "google"`), and DeepL Free keys. Neither is
    on by default and neither should be used for confidential messages.
- **Debug access to Slack:** the translator controls Slack through
  `--remote-debugging-pipe`, which only it can use. **No network port is
  opened**, so other programs, sandboxed apps and other users on the machine
  cannot reach the Slack session through it. (Malware already running as you
  can still read Slack's files directly; this does not change that.)
- **Disk cache:** translations are kept in
  `~/.cache/slack-translate/cache.sqlite` (owner-only, up to about 1 GB, least
  recently used dropped first) so nothing is translated twice. The original
  text is stored only as a SHA-256 hash. Translations made earlier by DeepL
  or Google are still reused after switching to a model. Delete the folder to
  clear it, or set `disk_cache = false`.
- The translator does not read, log or store Slack tokens, cookies or local
  storage. Message text is never logged. API keys (for your organisation's
  server or DeepL, if used) are kept in `~/.config/slack-translate/env`
  (owner-only), read from the environment, and sent only to that service.
- **Ollama** is reachable only from your own computer (`127.0.0.1`) unless
  you set it up otherwise. Don't expose it to the network: anyone who can
  reach it can use your models.

## Development

`./slack_translate.py --debug-port` uses a localhost debug port instead of the
pipe. It starts Slack with the port if it isn't running, and Slack keeps
running when the translator exits, so you can restart the translator after
each change without restarting Slack. Run it with the installed Python
(`~/.local/share/slack-translate/.venv/bin/python`) or any Python 3.11+ with
`httpx` and `websockets`. If your setup uses an API key, load it first:
`set -a; . ~/.config/slack-translate/env; set +a`.

The model backend (`LLMBackend` in `slack_translate.py`) sends one chat
request per text with a fixed prompt and one worked example, then repairs
what models commonly get wrong: dropped or invented `⟦n⟧` markers (which
stand for links, mentions, code and emoji), Markdown bullets, stray
formatting.

**While the port is open, any local program can take full control of your
Slack session** (read every message, act as you, read session tokens). It is
bound to 127.0.0.1 only; never change that or forward the port. Quit Slack and
start it normally when you're done.

Slack's DOM selectors all live in the `SEL` object at the top of `inject.js`.
To inspect the live page in port mode, open `chrome://inspect` in Chromium.
