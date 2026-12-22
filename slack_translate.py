#!/usr/bin/env python3
"""Translate Russian Slack messages in the desktop app, over the Chrome DevTools Protocol.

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
import os
import random
import sqlite3
import subprocess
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

    @staticmethod
    def check_key() -> str:
        key = os.environ.get("DEEPL_AUTH_KEY", "").strip()
        if not key:
            raise SystemExit(
                "backend 'deepl' needs the DEEPL_AUTH_KEY environment variable "
                "(see ~/.config/slack-translate/env in the README)"
            )
        return key

    def __init__(self, client: httpx.AsyncClient):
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


def build_script(cfg) -> str:
    js = (HERE / "inject.js").read_text()
    page_cfg = {
        "enabled": True,
        "label": cfg["label"],
        "position": cfg["position"],
        "collapseOriginal": bool(cfg["collapse_original"]),
        "translateCode": bool(cfg["translate_code"]),
        "skipChannels": list(cfg.get("skip_channels", [])),
        "toggleKey": cfg["toggle_key"],
    }
    return js.replace("__SLACK_TRANSLATE_CONFIG__", json.dumps(page_cfg))


def make_translator(cfg, client: httpx.AsyncClient) -> "Translator":
    backend = BACKENDS[cfg["backend"]](client)
    disk = None
    if cfg["disk_cache"]:
        path = Path(os.path.expanduser(cfg["disk_cache_path"]))
        disk = DiskCache(path, int(float(cfg["disk_cache_max_mb"]) * 1024 * 1024))
    return Translator(backend, cfg["source"], cfg["target"], int(cfg["max_concurrency"]), disk=disk)


# --------------------------------------------------------------- launching Slack


def profile_dir(cfg) -> str:
    return os.path.expanduser(cfg["profile_dir"])


def slack_running(profile: str) -> bool:
    """Is a Slack using our profile already running? (Linux: scans /proc.)"""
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


def forward_to_running_slack(cfg, urls: list[str]):
    """Hand slack:// links (or just focus) to the running Slack and return."""
    cmd = [*cfg["slack_command"], f"--user-data-dir={profile_dir(cfg)}", *urls]
    subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=60, check=False)


def launch_slack_with_pipe(cfg, urls: list[str]):
    """Start Slack with CDP on fds 3 (its input) and 4 (its output).

    Returns (process, our read fd, our write fd). Call before any event loop or
    thread exists: the fds are set up in the child with preexec_fn.
    """
    to_slack_r, to_slack_w = os.pipe()
    from_slack_r, from_slack_w = os.pipe()
    # Move Slack's ends above 10 so dup2 onto 3/4 can't clobber them.
    child_in = fcntl.fcntl(to_slack_r, fcntl.F_DUPFD_CLOEXEC, 10)
    child_out = fcntl.fcntl(from_slack_w, fcntl.F_DUPFD_CLOEXEC, 10)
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


def load_config(path: Path) -> dict:
    cfg = {
        "slack_command": ["flatpak", "run", "com.slack.Slack"],
        "profile_dir": "~/.var/app/com.slack.Slack/config/Slack-translate",
        "port": 9222, "source": "ru", "target": "en", "backend": "google",
        "label": "[EN]", "position": "above",
        "collapse_original": True, "translate_code": True,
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
    ap = argparse.ArgumentParser(
        description="Start Slack with Russian messages translated to English. "
        "If Slack is already running, pass any slack:// links to it and exit."
    )
    ap.add_argument("urls", nargs="*", help="slack:// links to open")
    ap.add_argument("-c", "--config", type=Path, default=HERE / "config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument(
        "--debug-port", action="store_true",
        help="development: use the debug port from config instead of a pipe, so the "
        "translator can be restarted without restarting Slack. Any local program "
        "can control Slack while the port is open.",
    )
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    cfg = load_config(args.config)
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
