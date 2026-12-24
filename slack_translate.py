#!/usr/bin/env python3
"""Translate Slack messages (Russian to English, or English to Russian) in the
desktop app, over the Chrome DevTools Protocol. Linux and macOS.

Starts Slack with --remote-debugging-pipe (no network port), injects inject.js
into its pages, and answers the page's translation requests. Exits when Slack
quits. --debug-port uses a localhost port instead, for development.

Message text is never logged. Slack tokens, cookies and storage are never read.
"""

import argparse
import asyncio
import fcntl
import hashlib
import itertools
import json
import logging
import logging.handlers
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections import OrderedDict
from pathlib import Path

import httpx
import websockets

HERE = Path(__file__).resolve().parent
log = logging.getLogger("slack-translate")
IS_MAC = sys.platform == "darwin"
USER_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "slack-translate"
MAC_SLACK_APP = "/Applications/Slack.app"


# ---------------------------------------------------------------- disk cache


class DiskCache:
    """Persistent translation cache in SQLite, evicting least recently used.

    Keyed by a SHA-256 of (backend, languages, source text), so the source
    text is not stored; the translations are. The file is created
    readable by the owner only. Size is measured as stored payload bytes, so
    the file itself can run somewhat larger than max_bytes.
    """

    ENTRY_OVERHEAD = 100  # rough per-row cost on top of the stored text

    def __init__(self, path: Path, max_bytes: int):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        self.max_bytes = max_bytes
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            " key TEXT PRIMARY KEY, value TEXT NOT NULL,"
            " size INTEGER NOT NULL, last_used INTEGER NOT NULL)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS cache_lru ON cache(last_used)")
        self.total = self.db.execute("SELECT COALESCE(SUM(size), 0) FROM cache").fetchone()[0]
        count = self.db.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        log.info("disk cache: %d entries, %.1f MB of %.0f MB", count, self.total / 1e6, max_bytes / 1e6)

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM cache WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        self.db.execute("UPDATE cache SET last_used = ? WHERE key = ?", (int(time.time()), key))
        return row[0]

    def put(self, key: str, value: str):
        size = len(value.encode()) + len(key) + self.ENTRY_OVERHEAD
        old = self.db.execute("SELECT size FROM cache WHERE key = ?", (key,)).fetchone()
        self.db.execute(
            "INSERT OR REPLACE INTO cache (key, value, size, last_used) VALUES (?, ?, ?, ?)",
            (key, value, size, int(time.time())),
        )
        self.total += size - (old[0] if old else 0)
        if self.total > self.max_bytes:
            self._evict(int(self.max_bytes * 0.9))

    def _evict(self, target: int):
        freed = 0
        rows = self.db.execute("SELECT key, size FROM cache ORDER BY last_used").fetchall()
        doomed = []
        for key, size in rows:
            if self.total - freed <= target:
                break
            doomed.append((key,))
            freed += size
        self.db.executemany("DELETE FROM cache WHERE key = ?", doomed)
        self.total -= freed
        log.info("disk cache: evicted %d old entries", len(doomed))


# ---------------------------------------------------------------- translation


class TranslateError(Exception):
    pass


class GoogleBackend:
    """Unofficial translate.googleapis.com endpoint: no key, undocumented."""

    name = "google"
    URL = "https://translate.googleapis.com/translate_a/single"

    def __init__(self, client: httpx.AsyncClient, cfg=None):
        self.client = client

    async def translate(self, text: str, source: str, target: str) -> str:
        params = {"client": "gtx", "sl": source, "tl": target, "dt": "t"}
        # POST so long messages don't hit URL length limits.
        r = await self.client.post(self.URL, params=params, data={"q": text})
        # Google signals "unusual traffic" with a 429 or a redirect to /sorry.
        if r.status_code == 429 or (
            r.is_redirect and "/sorry" in r.headers.get("location", "")
        ):
            raise RateLimited("rate limited by Google")
        if r.status_code != 200:
            raise TranslateError(f"HTTP {r.status_code}")
        try:
            data = r.json()
            return "".join(seg[0] for seg in data[0] if seg and seg[0])
        except (ValueError, TypeError, IndexError) as e:
            raise TranslateError("unexpected response format") from e


class RateLimited(TranslateError):
    pass


class QuotaExceeded(TranslateError):
    pass


class DeepLBackend:
    """DeepL API (Free or Pro). Key from the DEEPL_AUTH_KEY environment variable."""

    name = "deepl"

    @staticmethod
    def check_key() -> str:
        key = os.environ.get("DEEPL_AUTH_KEY", "").strip()
        if not key:
            raise SystemExit(
                "backend 'deepl' needs the DEEPL_AUTH_KEY environment variable "
                "(run install.sh again, or see ~/.config/slack-translate/env in the README)"
            )
        return key

    def __init__(self, client: httpx.AsyncClient, cfg=None):
        self.client = client
        self.key = self.check_key()
        # Free-plan keys end in ":fx" and use a different host.
        host = "api-free.deepl.com" if self.key.endswith(":fx") else "api.deepl.com"
        self.url = f"https://{host}/v2/translate"

    async def translate(self, text: str, source: str, target: str) -> str:
        target = {"en": "EN-US", "pt": "PT-PT"}.get(target.lower(), target).upper()
        r = await self.client.post(
            self.url,
            headers={"Authorization": f"DeepL-Auth-Key {self.key}"},
            json={
                "text": [text],
                "source_lang": source.upper(),
                "target_lang": target,
                "preserve_formatting": True,
            },
        )
        if r.status_code in (429, 529):
            raise RateLimited("rate limited by DeepL")
        if r.status_code == 456:
            raise QuotaExceeded("DeepL monthly quota used up")
        if r.status_code in (401, 403):
            raise TranslateError("DeepL rejected the API key")
        if r.status_code != 200:
            raise TranslateError(f"HTTP {r.status_code}")
        try:
            return r.json()["translations"][0]["text"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise TranslateError("unexpected response format") from e


class LLMBackend:
    """A language model behind an OpenAI-compatible chat API: Ollama, vLLM,
    llama.cpp, LM Studio and most self-hosted LLM servers. Run it on your own
    machine or network and message text never leaves it.

    Settings are in the [llm] table. An API key, if the server needs one, is
    read from the environment variable named by llm.api_key_env.
    """

    LANGS = {"ru": "Russian", "en": "English"}
    MARKER = re.compile(r"\u27E6\s*(\d+)\s*\u27E7")
    THINK = re.compile(r"<think>.*?</think>", re.S)

    def __init__(self, client: httpx.AsyncClient, cfg=None):
        llm = (cfg or {}).get("llm", {})
        self.client = client
        self.model = llm.get("model") or "gemma3:4b"
        self.url = (llm.get("url") or "http://127.0.0.1:11434/v1").rstrip("/") + "/chat/completions"
        self.timeout = float(llm.get("timeout", 120))
        key_env = llm.get("api_key_env", "")
        self.key = os.environ.get(key_env, "").strip() if key_env else ""
        # The model is part of the cache key: a better model's translations
        # don't get mixed up with an older one's.
        self.name = f"llm:{self.model}"

    def prompt(self, source: str, target: str) -> str:
        src, tgt = self.LANGS.get(source, source), self.LANGS.get(target, target)
        return (
            f"You translate Slack chat messages from {src} to {tgt}. Reply with the "
            f"{tgt} translation only: no notes, quotes, explanations or alternatives. "
            "Keep the tone (casual stays casual). Keep line breaks and bullet "
            "characters exactly. Do not add emoji. Keep every marker such as "
            "\u27E60\u27E7 exactly as written: each stands for a link, @mention, code or "
            "emoji. A marker at the start is the person being addressed: keep it at "
            "the start. Transliterate names as they are (\u0414\u0438\u043c\u0430 is Dima). "
            f"Keep code, numbers and anything already in {tgt} unchanged."
        )

    # One worked example, which models follow better than rules alone.
    EXAMPLE = {
        "ru": "\u27E60\u27E7 \u0433\u043b\u044f\u043d\u044c \u27E61\u27E7, \u043f\u043b\u0438\u0437:\n\u2022 \u0442\u0435\u0441\u0442\u044b \u0443\u043f\u0430\u043b\u0438\n\u2022 \u0434\u0435\u043f\u043b\u043e\u0439 \u0436\u0434\u0451\u0442",
        "en": "\u27E60\u27E7 take a look at \u27E61\u27E7, please:\n\u2022 the tests failed\n\u2022 the deploy is waiting",
    }

    async def translate(self, text: str, source: str, target: str) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        r = await self.client.post(
            self.url, headers=headers, timeout=self.timeout,
            json={
                "model": self.model,
                "temperature": 0,
                "stream": False,
                "messages": [
                    {"role": "system", "content": self.prompt(source, target)},
                    *([{"role": "user", "content": self.EXAMPLE[source]},
                       {"role": "assistant", "content": self.EXAMPLE[target]}]
                      if source in self.EXAMPLE and target in self.EXAMPLE else []),
                    {"role": "user", "content": text},
                ],
            },
        )
        if r.status_code in (429, 503):
            raise RateLimited("the LLM server is busy")
        if r.status_code in (401, 403):
            raise TranslateError("the LLM server rejected the API key")
        if r.status_code == 404:
            raise TranslateError(f"the LLM server has no model {self.model!r} (or wrong url)")
        if r.status_code != 200:
            raise TranslateError(f"HTTP {r.status_code}")
        try:
            out = r.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise TranslateError("unexpected response format") from e
        out = self.tidy(text, self.THINK.sub("", out))
        if not out:
            raise TranslateError("the model returned nothing")
        return self.fix_markers(text, out)

    BULLET = re.compile(r"^(\s*)(?:[*\-\u2022\u00b7]|\d+[.)])\s+")

    def tidy(self, source: str, out: str) -> str:
        """Undo the usual model habits: trailing spaces, stray empty bullets,
        Markdown bullets where the message had Slack's."""
        lines = [line.rstrip() for line in out.strip().split("\n")]
        while lines and lines[-1].strip() in ("", "*", "-", "\u2022"):
            lines.pop()
        if "\u2022 " in source:
            lines = [self.BULLET.sub(lambda m: m.group(1) + "\u2022 ", line)
                     if line.lstrip()[:1] in ("*", "-", "\u2022", "\u00b7") else line
                     for line in lines]
        return "\n".join(lines)

    def fix_markers(self, source: str, out: str) -> str:
        """Models sometimes drop or invent markers. Drop invented ones and add
        missing ones at the end, so no link or mention is ever lost."""
        want = self.MARKER.findall(source)
        seen = []
        def keep(m):
            n = m.group(1)
            if n in want and n not in seen:
                seen.append(n)
                return f"\u27E6{n}\u27E7"
            return ""
        fixed = self.MARKER.sub(keep, out)
        if fixed != out:  # something was dropped: close the gap it left
            fixed = re.sub(r"(?<=\S)[ \t]{2,}(?=\S)", " ", fixed)
        out = fixed
        missing = [n for n in want if n not in seen]
        lead = self.MARKER.match(source.lstrip())
        if lead and lead.group(1) in missing:  # the addressee goes first
            missing.remove(lead.group(1))
            out = f"\u27E6{lead.group(1)}\u27E7 " + out.lstrip()
        if missing:
            out = out.rstrip() + " " + " ".join(f"\u27E6{n}\u27E7" for n in missing)
        return out


BACKENDS = {"google": GoogleBackend, "deepl": DeepLBackend, "llm": LLMBackend}


class Translator:
    """Backend + in-memory LRU cache + concurrency limit + rate-limit cooldown.

    When the backend rate-limits us, every request pauses until a cooldown
    passes (1 min, doubling to 30 min while it keeps happening) instead of
    retrying into the block. Requests are also spaced out to avoid bursts.
    """

    MIN_INTERVAL = 0.3  # seconds between request starts
    COOLDOWN_START, COOLDOWN_MAX = 60.0, 1800.0
    QUOTA_RECHECK = 3600.0  # while on the fallback, try the main backend this often

    def __init__(self, backend, source, target, max_concurrency, cache_size=5000, disk=None,
                 fallback=None):
        self.backend = backend
        self.fallback = fallback  # used while the main backend's quota is used up
        self.primary_off_until = 0.0
        self.disk = disk
        self.source = source
        self.target = target
        self.sem = asyncio.Semaphore(max_concurrency)
        self.pace_lock = asyncio.Lock()
        self.last_start = 0.0
        self.blocked_until = 0.0
        self.cooldown = self.COOLDOWN_START
        self.cache: OrderedDict[str, str] = OrderedDict()
        self.cache_size = cache_size
        self.inflight: dict[str, asyncio.Future] = {}

    def _key(self, backend, text: str) -> str:
        name = backend if isinstance(backend, str) else backend.name
        raw = "\0".join((name, self.source, self.target, text))
        return hashlib.sha256(raw.encode()).hexdigest()

    # Read-only: translations these made earlier are still reused after you
    # switch backend, so the switch doesn't send any message again.
    EARLIER_BACKENDS = ("deepl", "google")

    def _cached(self, text: str) -> str | None:
        """A translation from the main backend, else the fallback, else one
        made earlier by another backend."""
        names = [b.name for b in (self.backend, self.fallback) if b]
        names += [n for n in self.EARLIER_BACKENDS if n not in names]
        for name in names:
            key = self._key(name, text)
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            if self.disk and (result := self.disk.get(key)) is not None:
                self._remember(key, result)
                return result
        return None

    async def translate(self, text: str) -> str:
        if (result := self._cached(text)) is not None:
            return result
        key = self._key(self.backend, text)
        if key in self.inflight:  # same text requested twice (e.g. two pages)
            return await asyncio.shield(self.inflight[key])
        fut = asyncio.get_running_loop().create_future()
        self.inflight[key] = fut
        try:
            result, used = await self._translate_uncached(text)
            done_key = self._key(used, text)
            self._remember(done_key, result)
            if self.disk:
                self.disk.put(done_key, result)
            fut.set_result(result)
            return result
        except Exception as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            del self.inflight[key]

    def _remember(self, key: str, result: str):
        self.cache[key] = result
        if len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    async def _wait_turn(self):
        """Wait out any rate-limit block, then keep MIN_INTERVAL between starts."""
        async with self.pace_lock:
            while (wait := max(self.blocked_until, self.last_start + self.MIN_INTERVAL) - self._now()) > 0:
                await asyncio.sleep(wait)
            self.last_start = self._now()

    def _rate_limited(self):
        if self._now() < self.blocked_until:
            return  # another request already started this cooldown
        self.blocked_until = self._now() + self.cooldown + random.uniform(0, 5)
        log.warning("rate limited by the backend; pausing all requests for %.0fs", self.cooldown)
        self.cooldown = min(self.cooldown * 2, self.COOLDOWN_MAX)

    def _pick_backend(self):
        if self.fallback and self._now() < self.primary_off_until:
            return self.fallback
        return self.backend

    async def _translate_uncached(self, text: str):
        """Returns (translation, the backend that made it)."""
        net_errors = 0
        while True:
            async with self.sem:
                await self._wait_turn()
                backend = self._pick_backend()
                try:
                    result = await backend.translate(text, self.source, self.target)
                    self.cooldown = self.COOLDOWN_START
                    if backend is self.backend and self.primary_off_until:
                        self.primary_off_until = 0.0
                        log.info("%s works again; using it instead of %s",
                                 self.backend.name, self.fallback.name)
                    return result, backend
                except QuotaExceeded:
                    if not self.fallback or backend is self.fallback:
                        raise
                    if self._now() >= self.primary_off_until:
                        log.warning("%s quota used up; using %s, trying %s again hourly",
                                    self.backend.name, self.fallback.name, self.backend.name)
                    self.primary_off_until = self._now() + self.QUOTA_RECHECK
                    continue  # straight on to the fallback
                except RateLimited:
                    self._rate_limited()  # then loop: waits out the block
                except httpx.HTTPError as e:
                    net_errors += 1
                    if net_errors >= 3:
                        raise TranslateError(type(e).__name__) from e
                    log.warning("network error (%s); retrying", type(e).__name__)
            if net_errors:
                await asyncio.sleep(2 ** net_errors)


# ------------------------------------------------------------------------ CDP
#
# One browser-level CDP connection, over either transport:
#   pipe (default): Slack is started by us with --remote-debugging-pipe and
#                   speaks CDP on fds 3/4. No port is opened, so no other
#                   program can reach the session. Slack quits when we exit.
#   port (--debug-port, for development): WebSocket to 127.0.0.1:<port>.
# Slack's pages are found with Target.setDiscoverTargets and attached to as
# flattened sessions, so both transports share all the code below.


class WebSocketTransport:
    def __init__(self, ws):
        self.ws = ws

    async def send(self, data: str):
        await self.ws.send(data)

    async def messages(self):
        async for raw in self.ws:
            yield raw


class PipeTransport:
    """CDP over --remote-debugging-pipe: NUL-terminated JSON messages."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    @classmethod
    async def open(cls, read_fd: int, write_fd: int):
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read_fd, "rb", buffering=0)
        )
        transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, os.fdopen(write_fd, "wb", buffering=0)
        )
        writer = asyncio.StreamWriter(transport, protocol, None, loop)
        return cls(reader, writer)

    async def send(self, data: str):
        self.writer.write(data.encode() + b"\0")
        await self.writer.drain()

    async def messages(self):
        while True:
            try:
                raw = await self.reader.readuntil(b"\0")
            except asyncio.IncompleteReadError:
                return  # Slack closed the pipe: it has quit
            yield raw[:-1]


class CDP:
    def __init__(self, transport):
        self.transport = transport
        self.ids = itertools.count(1)
        self.waiting: dict[int, asyncio.Future] = {}
        self.handlers = {}  # method -> fn(params, session_id)

    async def send(self, method, params=None, session=None):
        msg_id = next(self.ids)
        msg = {"id": msg_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = asyncio.get_running_loop().create_future()
        self.waiting[msg_id] = fut
        await self.transport.send(json.dumps(msg))
        return await fut

    async def run(self):
        try:
            async for raw in self.transport.messages():
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self.waiting.pop(msg["id"], None)
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(msg["error"].get("message")))
                        else:
                            fut.set_result(msg.get("result", {}))
                elif handler := self.handlers.get(msg.get("method")):
                    try:
                        handler(msg.get("params", {}), msg.get("sessionId"))
                    except Exception:
                        log.exception("error in %s handler", msg.get("method"))
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("CDP connection closed"))


def is_slack_page(info: dict) -> bool:
    return info.get("type") == "page" and info.get("url", "").startswith("https://app.slack.com/")


class SlackAttacher:
    """Finds Slack's pages, injects inject.js and answers translation requests."""

    def __init__(self, cdp: CDP, script: str, translator: "Translator"):
        self.cdp = cdp
        self.script = script
        self.translator = translator
        self.sessions: dict[str, str] = {}  # targetId -> sessionId
        self.attaching: set[str] = set()
        self.tasks: set[asyncio.Task] = set()
        cdp.handlers["Target.targetCreated"] = self.on_target
        cdp.handlers["Target.targetInfoChanged"] = self.on_target
        cdp.handlers["Target.targetDestroyed"] = lambda p, _: self.sessions.pop(p.get("targetId"), None)
        cdp.handlers["Target.detachedFromTarget"] = self.on_detached
        cdp.handlers["Runtime.bindingCalled"] = self.on_binding

    async def start(self):
        # Reports existing targets too, then every new or navigated one.
        await self.cdp.send("Target.setDiscoverTargets", {"discover": True})

    def spawn(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def close(self):
        for t in self.tasks:
            t.cancel()

    def on_target(self, params, _session):
        info = params.get("targetInfo", {})
        tid = info.get("targetId")
        if is_slack_page(info) and tid not in self.sessions and tid not in self.attaching:
            self.attaching.add(tid)
            self.spawn(self.attach(tid))

    def on_detached(self, params, _session):
        sid = params.get("sessionId")
        for tid, s in list(self.sessions.items()):
            if s == sid:
                del self.sessions[tid]

    async def attach(self, tid: str):
        try:
            res = await self.cdp.send("Target.attachToTarget", {"targetId": tid, "flatten": True})
            sid = res["sessionId"]
            self.sessions[tid] = sid
            await self.cdp.send("Runtime.enable", session=sid)
            await self.cdp.send("Page.enable", session=sid)
            await self.cdp.send("Runtime.addBinding", {"name": "__translate"}, sid)
            # Survives reloads; removed automatically when this session closes.
            await self.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": self.script}, sid)
            res = await self.cdp.send("Runtime.evaluate", {"expression": self.script}, sid)
            if "exceptionDetails" in res:
                log.error("inject failed: %s", res["exceptionDetails"].get("text"))
            log.info("attached to Slack page %s", tid)
        except Exception as e:
            log.warning("could not attach to Slack page: %s", type(e).__name__)
        finally:
            self.attaching.discard(tid)

    def on_binding(self, params, session):
        if params.get("name") == "__translate" and session:
            self.spawn(self.handle(params.get("payload", ""), session))

    async def handle(self, payload: str, session: str):
        try:
            req = json.loads(payload)
            msg_id, text = int(req["id"]), str(req["text"])
        except (ValueError, KeyError, TypeError):
            return
        try:
            reply = {"id": msg_id, "text": await self.translator.translate(text)}
        except Exception as e:
            log.warning("translation failed: %s", type(e).__name__)
            reply = {"id": msg_id, "error": str(e) or type(e).__name__}
        try:
            # json.dumps output is a valid JS literal; never build JS by joining strings.
            expr = f"window.__slackTranslate && window.__slackTranslate.deliver({json.dumps(reply)})"
            await self.cdp.send("Runtime.evaluate", {"expression": expr}, session)
        except Exception:
            pass  # page reloaded or went away; it will ask again


UI_TEXT = {
    "en": {"showOriginal": "show original \u25B8", "hideOriginal": "hide original \u25BE"},
    "ru": {"showOriginal": "\u043f\u043e\u043a\u0430\u0437\u0430\u0442\u044c \u043e\u0440\u0438\u0433\u0438\u043d\u0430\u043b \u25B8",
           "hideOriginal": "\u0441\u043a\u0440\u044b\u0442\u044c \u043e\u0440\u0438\u0433\u0438\u043d\u0430\u043b \u25BE"},
}


def build_script(cfg) -> str:
    js = (HERE / "inject.js").read_text()
    latin = cfg["source"] == "en"
    page_cfg = {
        "enabled": True,
        "sourceScript": "latin" if latin else "cyrillic",
        "text": UI_TEXT[cfg["target"]],
        "label": cfg["label"],
        "position": cfg["position"],
        "collapseOriginal": bool(cfg["collapse_original"]),
        # Code is almost all Latin letters: translating it from English would
        # mangle every snippet, so code is only ever translated from Russian.
        "translateCode": bool(cfg["translate_code"]) and not latin,
        "skipChannels": list(cfg.get("skip_channels", [])),
        "toggleKey": cfg["toggle_key"],
    }
    return js.replace("__SLACK_TRANSLATE_CONFIG__", json.dumps(page_cfg))


def make_translator(cfg, client: httpx.AsyncClient) -> "Translator":
    backend = BACKENDS[cfg["backend"]](client, cfg)
    fallback = None
    if cfg["fallback"] and cfg["fallback"] != cfg["backend"]:
        fallback = BACKENDS[cfg["fallback"]](client, cfg)
    disk = None
    if cfg["disk_cache"]:
        path = Path(os.path.expanduser(cfg["disk_cache_path"]))
        disk = DiskCache(path, int(float(cfg["disk_cache_max_mb"]) * 1024 * 1024))
    return Translator(backend, cfg["source"], cfg["target"], int(cfg["max_concurrency"]),
                      disk=disk, fallback=fallback)


# --------------------------------------------------------------- launching Slack


def profile_dir(cfg) -> str:
    return os.path.expanduser(cfg["profile_dir"])


def slack_running(profile: str) -> bool:
    """Is a Slack using our profile already running?"""
    if IS_MAC:
        return any(f"--user-data-dir={profile}" in a for a in mac_slack_processes())
    flag = f"--user-data-dir={profile}".encode()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if flag in args and any(b"slack" in a.lower() for a in args[:2]):
            return True
    return False


def mac_slack_processes() -> list[str]:
    """Command lines of running Slack main processes (macOS)."""
    exe = f"{MAC_SLACK_APP}/Contents/MacOS/Slack"
    try:
        out = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line for line in out.splitlines() if line.startswith(exe)]


def mac_notify(title: str, text: str):
    # Both strings are passed as arguments, never pasted into the script.
    script = ("on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\n"
              "end run")
    subprocess.run(["osascript", "-e", script, title, text], timeout=10, check=False,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check_restarted_without_us(profile: str):
    """macOS: Slack's updater relaunches Slack without our flags. Say so."""
    time.sleep(20)
    others = [a for a in mac_slack_processes() if f"--user-data-dir={profile}" not in a]
    if others:
        log.warning("Slack is running again without translation (probably after an update)")
        mac_notify("Slack translation is off",
                   "Slack restarted without translation, probably after an update. "
                   "Quit Slack (\u2318Q) and open \u201cSlack Translate\u201d.")


def forward_to_running_slack(cfg, urls: list[str]):
    """Hand slack:// links (or just focus) to the running Slack and return."""
    cmd = [*cfg["slack_command"], f"--user-data-dir={profile_dir(cfg)}", *urls]
    subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=60, check=False)


def dup_above(fd: int, low: int) -> int:
    """Duplicate fd to a close-on-exec fd numbered at least low."""
    if hasattr(fcntl, "F_DUPFD_CLOEXEC"):
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, low)
    new = fcntl.fcntl(fd, fcntl.F_DUPFD, low)
    os.set_inheritable(new, False)
    return new


def launch_slack_with_pipe(cfg, urls: list[str]):
    """Start Slack with CDP on fds 3 (its input) and 4 (its output).

    Returns (process, our read fd, our write fd). Call before any event loop or
    thread exists: the fds are set up in the child with preexec_fn.
    """
    to_slack_r, to_slack_w = os.pipe()
    from_slack_r, from_slack_w = os.pipe()
    # Move Slack's ends above 10 so dup2 onto 3/4 can't clobber them.
    child_in = dup_above(to_slack_r, 10)
    child_out = dup_above(from_slack_w, 10)
    os.close(to_slack_r)
    os.close(from_slack_w)

    def setup_fds():
        os.dup2(child_in, 3)  # dup2 clears close-on-exec, so 3 and 4 survive exec
        os.dup2(child_out, 4)

    profile = profile_dir(cfg)
    os.makedirs(profile, exist_ok=True)
    cmd = [*cfg["slack_command"], f"--user-data-dir={profile}", "--remote-debugging-pipe", *urls]
    # close_fds=False keeps 3/4; everything else Python opens is non-inheritable.
    proc = subprocess.Popen(cmd, preexec_fn=setup_fds, close_fds=False,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    os.close(child_in)
    os.close(child_out)
    return proc, from_slack_r, to_slack_w


def launch_slack_with_port(cfg):
    """Development: start Slack with the debug port, detached from us."""
    port = int(cfg["port"])
    profile = profile_dir(cfg)
    os.makedirs(profile, exist_ok=True)
    cmd = [*cfg["slack_command"], f"--user-data-dir={profile}",
           f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


async def run_pipe(cfg, proc, read_fd, write_fd):
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        translator = make_translator(cfg, client)
        cdp = CDP(await PipeTransport.open(read_fd, write_fd))
        attacher = SlackAttacher(cdp, build_script(cfg), translator)
        reader = asyncio.create_task(cdp.run())
        try:
            await attacher.start()
            log.info("Slack started (debugging pipe, no port)")
            await reader
        finally:
            attacher.close()
    log.info("Slack has quit; exiting")
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    if IS_MAC:
        await asyncio.to_thread(check_restarted_without_us, profile_dir(cfg))


async def run_port(cfg):
    port = int(cfg["port"])
    version_url = f"http://127.0.0.1:{port}/json/version"
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        translator = make_translator(cfg, client)
        launched = waiting_logged = False
        while True:
            try:
                r = await client.get(version_url, timeout=3)
                ws_url = r.json()["webSocketDebuggerUrl"]
            except (httpx.HTTPError, OSError, ValueError, KeyError):
                if not launched and not slack_running(profile_dir(cfg)):
                    log.info("starting Slack with debug port %d", port)
                    launch_slack_with_port(cfg)
                    launched = True
                elif not waiting_logged:
                    log.info("waiting for Slack on 127.0.0.1:%d", port)
                    waiting_logged = True
                await asyncio.sleep(3)
                continue
            waiting_logged = False
            try:
                # websockets sends no Origin header, so Chromium accepts it
                # without --remote-allow-origins.
                async with websockets.connect(ws_url, max_size=None, ping_interval=None) as ws:
                    cdp = CDP(WebSocketTransport(ws))
                    attacher = SlackAttacher(cdp, build_script(cfg), translator)
                    reader = asyncio.create_task(cdp.run())
                    try:
                        await attacher.start()
                        await reader
                    finally:
                        attacher.close()
            except Exception as e:
                log.warning("connection ended: %s", type(e).__name__)
            log.info("detached from Slack")
            await asyncio.sleep(3)


DIRECTIONS = {"ru-en": ("ru", "en"), "en-ru": ("en", "ru")}


def default_slack() -> tuple[list[str], str]:
    """How to start Slack on this machine, and the profile folder to use."""
    if IS_MAC:
        # The binary itself, not `open`: Slack must inherit the pipe fds.
        return ([f"{MAC_SLACK_APP}/Contents/MacOS/Slack"],
                "~/Library/Application Support/Slack-translate")
    native = shutil.which("slack")
    flatpak = shutil.which("flatpak") and subprocess.run(
        ["flatpak", "info", "com.slack.Slack"], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
    if native and not flatpak:
        return [native], "~/.config/Slack-translate"
    return (["flatpak", "run", "com.slack.Slack"],
            "~/.var/app/com.slack.Slack/config/Slack-translate")


def load_config(paths: list[Path]) -> dict:
    """Defaults, then each existing file in paths, later files winning."""
    cfg = {
        "port": 9222, "direction": "ru-en", "backend": "google", "fallback": "",
        "label": "", "position": "above",
        "collapse_original": True, "translate_code": True,
        "disk_cache": False, "disk_cache_path": "~/.cache/slack-translate/cache.sqlite",
        "disk_cache_max_mb": 1024, "skip_channels": [], "max_concurrency": 2,
        "toggle_key": {"ctrl": True, "alt": True, "shift": False, "key": "t"},
    }
    for path in paths:
        if path.exists():
            for k, v in tomllib.loads(path.read_text()).items():
                # Tables ([llm], [toggle_key]) merge key by key.
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = v
    if cfg["backend"] not in BACKENDS:
        raise SystemExit(f"unknown backend {cfg['backend']!r}; have: {', '.join(BACKENDS)}")
    if cfg["fallback"] and cfg["fallback"] not in BACKENDS:
        raise SystemExit(f"unknown fallback {cfg['fallback']!r}; have: {', '.join(BACKENDS)}")
    if cfg["direction"] not in DIRECTIONS:
        raise SystemExit(f"unknown direction {cfg['direction']!r}; have: {', '.join(DIRECTIONS)}")
    cfg["source"], cfg["target"] = DIRECTIONS[cfg["direction"]]
    cfg["label"] = cfg["label"] or f"[{cfg['target'].upper()}]"
    if "slack_command" not in cfg or "profile_dir" not in cfg:
        command, profile = default_slack()
        cfg.setdefault("slack_command", command)
        cfg.setdefault("profile_dir", profile)
    return cfg


def main():
    ap = argparse.ArgumentParser(
        description="Start Slack with messages translated (Russian to English, or "
        "English to Russian). If Slack is already running, pass any slack:// links "
        "to it and exit."
    )
    ap.add_argument("urls", nargs="*", help="slack:// links to open")
    ap.add_argument(
        "-c", "--config", type=Path, default=USER_CONFIG / "config.toml",
        help="your settings, read on top of config.toml next to this script and "
        "the installer's choices in install.toml beside your settings "
        "(default: %(default)s)",
    )
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--log-file", type=Path, help="log here (rotated) instead of to stderr")
    ap.add_argument(
        "--debug-port", action="store_true",
        help="development: use the debug port from config instead of a pipe, so the "
        "translator can be restarted without restarting Slack. Any local program "
        "can control Slack while the port is open.",
    )
    # macOS before 10.9 adds a -psn_… argument when started from Finder.
    args = ap.parse_args([a for a in sys.argv[1:] if not a.startswith("-psn_")])
    handlers = None
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers = [logging.handlers.RotatingFileHandler(
            args.log_file, maxBytes=1_000_000, backupCount=1, encoding="utf-8")]
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    cfg = load_config([HERE / "config.toml", USER_CONFIG / "install.toml", args.config])
    try:
        if args.debug_port:
            asyncio.run(run_port(cfg))
        elif slack_running(profile_dir(cfg)):
            forward_to_running_slack(cfg, args.urls)
        else:
            if cfg["backend"] == "deepl":
                DeepLBackend.check_key()  # fail before starting Slack, not after
            proc, read_fd, write_fd = launch_slack_with_pipe(cfg, args.urls)
            asyncio.run(run_pipe(cfg, proc, read_fd, write_fd))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
