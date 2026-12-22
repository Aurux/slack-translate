#!/usr/bin/env python3
"""Translate Russian Slack messages in the desktop app, over the Chrome DevTools Protocol.

Attaches to a Slack started with --remote-debugging-port, injects inject.js, and
answers its translation requests. Keeps reconnecting, so it can run all the time.

Message text is never logged. Slack tokens, cookies and storage are never read.
"""

import argparse
import asyncio
import hashlib
import itertools
import json
import logging
import os
import random
import sqlite3
import time
import tomllib
from collections import OrderedDict
from pathlib import Path

import httpx
import websockets

HERE = Path(__file__).resolve().parent
log = logging.getLogger("slack-translate")


# ---------------------------------------------------------------- disk cache


class DiskCache:
    """Persistent translation cache in SQLite, evicting least recently used.

    Keyed by a SHA-256 of (backend, languages, source text), so the Russian
    source is not stored; the English translations are. The file is created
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

    def __init__(self, client: httpx.AsyncClient):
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


class DeepLBackend:
    """DeepL API (Free or Pro). Key from the DEEPL_AUTH_KEY environment variable."""

    name = "deepl"

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.key = os.environ.get("DEEPL_AUTH_KEY", "").strip()
        if not self.key:
            raise SystemExit("backend 'deepl' needs the DEEPL_AUTH_KEY environment variable")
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
            raise TranslateError("DeepL monthly quota used up")
        if r.status_code in (401, 403):
            raise TranslateError("DeepL rejected the API key")
        if r.status_code != 200:
            raise TranslateError(f"HTTP {r.status_code}")
        try:
            return r.json()["translations"][0]["text"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise TranslateError("unexpected response format") from e


BACKENDS = {"google": GoogleBackend, "deepl": DeepLBackend}


class Translator:
    """Backend + in-memory LRU cache + concurrency limit + rate-limit cooldown.

    When the backend rate-limits us, every request pauses until a cooldown
    passes (1 min, doubling to 30 min while it keeps happening) instead of
    retrying into the block. Requests are also spaced out to avoid bursts.
    """

    MIN_INTERVAL = 0.3  # seconds between request starts
    COOLDOWN_START, COOLDOWN_MAX = 60.0, 1800.0

    def __init__(self, backend, source, target, max_concurrency, cache_size=5000, disk=None):
        self.backend = backend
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

    def _key(self, text: str) -> str:
        raw = "\0".join((self.backend.name, self.source, self.target, text))
        return hashlib.sha256(raw.encode()).hexdigest()

    async def translate(self, text: str) -> str:
        key = self._key(text)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if self.disk and (result := self.disk.get(key)) is not None:
            self._remember(key, result)
            return result
        if key in self.inflight:  # same text requested twice (e.g. two pages)
            return await asyncio.shield(self.inflight[key])
        fut = asyncio.get_running_loop().create_future()
        self.inflight[key] = fut
        try:
            result = await self._translate_uncached(text)
            self._remember(key, result)
            if self.disk:
                self.disk.put(key, result)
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

    async def _translate_uncached(self, text: str) -> str:
        net_errors = 0
        while True:
            async with self.sem:
                await self._wait_turn()
                try:
                    result = await self.backend.translate(text, self.source, self.target)
                    self.cooldown = self.COOLDOWN_START
                    return result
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


class CDPSession:
    def __init__(self, ws):
        self.ws = ws
        self.ids = itertools.count(1)
        self.waiting: dict[int, asyncio.Future] = {}
        self.handlers = {}

    async def send(self, method, params=None):
        msg_id = next(self.ids)
        fut = asyncio.get_running_loop().create_future()
        self.waiting[msg_id] = fut
        await self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        return await fut

    async def run(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if "id" in msg:
                fut = self.waiting.pop(msg["id"], None)
                if fut and not fut.done():
                    if "error" in msg:
                        fut.set_exception(RuntimeError(msg["error"].get("message")))
                    else:
                        fut.set_result(msg.get("result", {}))
            elif handler := self.handlers.get(msg.get("method")):
                handler(msg.get("params", {}))
        for fut in self.waiting.values():
            if not fut.done():
                fut.set_exception(ConnectionError("CDP connection closed"))


def build_script(cfg) -> str:
    js = (HERE / "inject.js").read_text()
    page_cfg = {
        "enabled": True,
        "label": cfg["label"],
        "position": cfg["position"],
        "collapseOriginal": bool(cfg["collapse_original"]),
        "skipChannels": list(cfg.get("skip_channels", [])),
        "toggleKey": cfg["toggle_key"],
    }
    # json.dumps output is a valid JS literal; never build JS by joining strings.
    return js.replace("__SLACK_TRANSLATE_CONFIG__", json.dumps(page_cfg))


async def find_slack_pages(port) -> list[dict]:
    async with httpx.AsyncClient(timeout=3) as c:
        r = await c.get(f"http://127.0.0.1:{port}/json")
        r.raise_for_status()
    return [
        t for t in r.json()
        if t.get("type") == "page"
        and t.get("url", "").startswith("https://app.slack.com/")
        and t.get("webSocketDebuggerUrl")
    ]


async def attach(target, script, translator):
    ws_url = target["webSocketDebuggerUrl"]
    # websockets sends no Origin header by default, so Chromium accepts it
    # without --remote-allow-origins.
    async with websockets.connect(ws_url, max_size=None, ping_interval=None) as ws:
        cdp = CDPSession(ws)
        tasks: set[asyncio.Task] = set()

        async def handle(payload):
            try:
                req = json.loads(payload)
                msg_id, text = int(req["id"]), str(req["text"])
            except (ValueError, KeyError, TypeError):
                return
            try:
                reply = {"id": msg_id, "text": await translator.translate(text)}
            except Exception as e:
                log.warning("translation failed: %s", type(e).__name__)
                reply = {"id": msg_id, "error": str(e) or type(e).__name__}
            try:
                await cdp.send("Runtime.evaluate", {
                    "expression": f"window.__slackTranslate && window.__slackTranslate.deliver({json.dumps(reply)})",
                })
            except Exception:
                pass  # page reloaded or went away; it will ask again

        def on_binding(params):
            if params.get("name") != "__translate":
                return
            t = asyncio.create_task(handle(params.get("payload", "")))
            tasks.add(t)
            t.add_done_callback(tasks.discard)

        cdp.handlers["Runtime.bindingCalled"] = on_binding
        reader = asyncio.create_task(cdp.run())
        try:
            await cdp.send("Runtime.enable")
            await cdp.send("Page.enable")
            await cdp.send("Runtime.addBinding", {"name": "__translate"})
            # Survives reloads; removed automatically when this session closes.
            await cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": script})
            res = await cdp.send("Runtime.evaluate", {"expression": script})
            if "exceptionDetails" in res:
                log.error("inject failed: %s", res["exceptionDetails"].get("text"))
            log.info("attached to Slack page %s", target["id"])
            await reader
        finally:
            reader.cancel()
            for t in tasks:
                t.cancel()
    log.info("detached from Slack page %s", target["id"])


async def main_loop(cfg):
    script = build_script(cfg)
    port = int(cfg["port"])
    async with httpx.AsyncClient(timeout=10) as client:
        backend = BACKENDS[cfg["backend"]](client)
        disk = None
        if cfg["disk_cache"]:
            path = Path(os.path.expanduser(cfg["disk_cache_path"]))
            disk = DiskCache(path, int(float(cfg["disk_cache_max_mb"]) * 1024 * 1024))
        translator = Translator(
            backend, cfg["source"], cfg["target"], int(cfg["max_concurrency"]), disk=disk
        )
        sessions: dict[str, asyncio.Task] = {}
        waiting_logged = False
        while True:
            try:
                pages = await find_slack_pages(port)
                waiting_logged = False
            except (httpx.HTTPError, OSError, ValueError):
                pages = []
                if not waiting_logged:
                    log.info("waiting for Slack on 127.0.0.1:%d", port)
                    waiting_logged = True
            for page in pages:
                if page["id"] in sessions:
                    continue

                async def run(page=page):
                    try:
                        await attach(page, script, translator)
                    except Exception as e:
                        log.warning("session ended: %s", type(e).__name__)

                sessions[page["id"]] = asyncio.create_task(run())
            for pid, task in list(sessions.items()):
                if task.done():
                    del sessions[pid]
            await asyncio.sleep(3)


def load_config(path: Path) -> dict:
    cfg = {
        "port": 9222, "source": "ru", "target": "en", "backend": "google",
        "label": "[EN]", "position": "above",
        "collapse_original": True,
        "disk_cache": False, "disk_cache_path": "~/.cache/slack-translate/cache.sqlite",
        "disk_cache_max_mb": 1024, "skip_channels": [], "max_concurrency": 2,
        "toggle_key": {"ctrl": True, "alt": True, "shift": False, "key": "t"},
    }
    if path.exists():
        cfg.update(tomllib.loads(path.read_text()))
    if cfg["backend"] not in BACKENDS:
        raise SystemExit(f"unknown backend {cfg['backend']!r}; have: {', '.join(BACKENDS)}")
    return cfg


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=Path, default=HERE / "config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        asyncio.run(main_loop(load_config(args.config)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
