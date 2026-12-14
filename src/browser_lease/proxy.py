"""Proxy helpers for the browser session and for plain `requests` clients. Standard library only.

What is here: the proxy URL lookup, credential masking for logs, the Playwright and `requests` forms of a proxy, and the
monthly usage tally (requests, bytes, throttled answers per slot, source and kind), and `Relay`, the local proxy that
adds an upstream proxy's credentials for a browser that cannot take them on its command line. What stays with the
caller: its on/off, slot and retry settings, and where the tally is stored (through `UsageTally`).

Proxy URLs: one file per slot, `proxy_url_<slot>.txt` (the whole URL, credentials included; keep it mode 600), in
`~/.config/browser-lease/` (override: argument `directory`, or env `BROWSER_LEASE_PROXY_DIR`). Env
`BROWSER_LEASE_PROXY_URL_<slot>` beats the file. Rotation or a sticky session lives in the URL; nothing here is
vendor-specific.

A proxy URL carries credentials, so every message that could contain one goes through `mask`.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import select
import socket
import threading
import time
from datetime import datetime, tzinfo
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger("browser_lease")

SLOTS = (1, 2)
THROTTLE_CODES = (429, 999)   # 999 is a non-standard "request denied"
DIR_ENV = "BROWSER_LEASE_PROXY_DIR"
URL_ENV = "BROWSER_LEASE_PROXY_URL_{slot}"
DEFAULT_DIR = Path.home() / ".config" / "browser-lease"
KEY_PREFIX = "proxyuse:"
_CREDENTIALS = re.compile(r"(?<=//)[^/\s]*@")


def proxy_dir(directory=None) -> Path:
    return Path(directory or os.environ.get(DIR_ENV) or DEFAULT_DIR)


def proxy_url(slot, directory=None) -> str | None:
    """The full proxy URL for a slot (1 or 2), or None when the slot has none."""
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        return None
    if slot not in SLOTS:
        return None
    value = os.environ.get(URL_ENV.format(slot=slot), "").strip()
    if value:
        return value
    try:
        return (proxy_dir(directory) / f"proxy_url_{slot}.txt").read_text().strip() or None
    except OSError:
        return None


def configured(directory=None) -> bool:
    return any(proxy_url(slot, directory) for slot in SLOTS)


def mask(text, urls=None) -> str:
    """`text` with proxy credentials removed: `//user:pass@` becomes `//***@`, and any user name or password (4+
    characters) of `urls` (default: every configured slot) that appears on its own is starred."""
    text = _CREDENTIALS.sub("***@", str(text))
    for url in (urls if urls is not None else [proxy_url(slot) for slot in SLOTS]):
        if not url:
            continue
        try:
            parts = urlsplit(url)
            secrets = {parts.username, parts.password, unquote(parts.username or ""), unquote(parts.password or "")}
        except ValueError:
            continue
        for value in sorted((v for v in secrets if v and len(v) >= 4), key=len, reverse=True):
            text = text.replace(value, "***")
    return text


def playwright_proxy(url: str) -> dict:
    """The proxy in Playwright's (and Camoufox's) form: server without credentials, user name and password apart."""
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError("proxy URL has no host")
    server = f"{parts.scheme or 'http'}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    proxy = {"server": server}
    if parts.username:
        proxy["username"] = unquote(parts.username)
    if parts.password:
        proxy["password"] = unquote(parts.password)
    return proxy


def requests_proxies(url: str) -> dict:
    """The proxy in `requests` / curl_cffi form."""
    return {"http": url, "https": url}


def month(now: datetime | None = None, tz: tzinfo | None = None) -> str:
    """The tally month, `YYYY-MM` in `tz` (default: the system's local zone)."""
    return (now or datetime.now(tz)).astimezone(tz).strftime("%Y-%m")


def month_key(now: datetime | None = None, tz: tzinfo | None = None) -> str:
    return f"{KEY_PREFIX}{month(now, tz)}"


def response_bytes(response) -> int:
    """Body size of a `requests`-like response (decompressed, as the client holds it)."""
    content = getattr(response, "content", None)
    if content is None:
        content = (getattr(response, "text", None) or "").encode()
    return len(content)


def add_usage(data: dict | None, *, slot, source: str, kind: str, nbytes: int, throttled: bool = False,
              requests: int = 1) -> dict:
    """`data` (a month's tally, `{slot: {source: {kind: {requests, bytes, throttled}}}}`) with one count added."""
    data = data if isinstance(data, dict) else {}
    entry = (data.setdefault(str(slot), {}).setdefault(source, {})
             .setdefault(kind, {"requests": 0, "bytes": 0, "throttled": 0}))
    entry["requests"] = int(entry.get("requests", 0)) + int(requests)
    entry["bytes"] = int(entry.get("bytes", 0)) + int(nbytes)
    entry["throttled"] = int(entry.get("throttled", 0)) + (1 if throttled else 0)
    return data


def usage_summary(data: dict | None, source: str | None = None) -> dict:
    """Per slot totals of a month's tally, for one source or all: `{slot: {requests, bytes, throttled, mb}}`."""
    summary = {}
    for slot, sources in sorted((data or {}).items()) if isinstance(data, dict) else ():
        kinds = [k for name, by_kind in (sources or {}).items() if source in (None, name)
                 for k in (by_kind or {}).values() if isinstance(k, dict)]
        if not kinds:
            continue
        total = {field: sum(int(k.get(field, 0)) for k in kinds) for field in ("requests", "bytes", "throttled")}
        summary[slot] = {**total, "mb": round(total["bytes"] / 1e6, 2)}
    return summary


class UsageTally:
    """The monthly tally, kept wherever the app keeps it. `update(key, change)` must atomically replace the JSON text
    stored under `key` (None when absent) with `change(old_text)`; `load(key)` returns the text or None.
    A SQLite key-value table inside one immediate transaction does it. `tz` (a `tzinfo`, e.g. `ZoneInfo("UTC")`)
    sets where a month begins; the default is the system's local zone."""

    def __init__(self, update, load=None, *, tz: tzinfo | None = None):
        self._update, self._load, self._tz = update, load, tz

    def record(self, *, slot, source: str, kind: str, nbytes: int, throttled: bool = False, requests: int = 1,
               now: datetime | None = None) -> None:
        """Count proxied use. Never raises."""
        def change(old):
            try:
                data = json.loads(old) if old else {}
            except ValueError:
                data = {}
            return json.dumps(add_usage(data, slot=slot, source=source, kind=kind, nbytes=nbytes,
                                        throttled=throttled, requests=requests))
        try:
            self._update(month_key(now, self._tz), change)
        except Exception as exc:
            log.warning("proxy usage not recorded: %s", mask(f"{type(exc).__name__}: {exc}"))

    def record_response(self, *, slot, source: str, kind: str, response, now: datetime | None = None) -> None:
        """Count one proxied `requests`-like response (throttled when its status is 429 or 999). Never raises."""
        try:
            nbytes, status = response_bytes(response), getattr(response, "status_code", None)
        except Exception as exc:
            log.warning("proxy usage not recorded: %s", mask(f"{type(exc).__name__}: {exc}"))
            return
        self.record(slot=slot, source=source, kind=kind, nbytes=nbytes, throttled=status in THROTTLE_CODES, now=now)

    def month_data(self, now: datetime | None = None) -> dict:
        if self._load is None:
            return {}
        try:
            data = json.loads(self._load(month_key(now, self._tz)) or "null")
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def month_bytes(self, source: str | None = None, now: datetime | None = None) -> int:
        """This month's bytes for one source (or all), across slots: what a monthly cap compares against."""
        return sum(row["bytes"] for row in usage_summary(self.month_data(now), source).values())


class Relay:
    """A local HTTP proxy that chains to an upstream proxy and adds its credentials (call 3: Chromium takes none on its
    command line, and SeleniumBase's own way writes them to disk). `start()` listens on `127.0.0.1`, a port the kernel
    picks, and returns it; point the browser at `127.0.0.1:<port>`.

    - `CONNECT host:port` (HTTPS): a new upstream connection sends `CONNECT` with `Proxy-Authorization`; the upstream's
      reply head goes to the browser unchanged (a 407 reaches it as the proxy's answer); on 200 the bytes pipe both ways.
    - An absolute-URI request (`GET http://...`): forwarded on a new upstream connection with the browser's
      `Proxy-Authorization` and `Proxy-Connection` replaced and `Connection: close`, one request per connection.
    - Anything else, or a head over 64 KB: 400.
    - One upstream connection per client connection, never pooled: the exit behaves as with the browser talking to the
      proxy itself.

    `bytes` counts every byte sent to and received from the upstream (request heads, TLS and the browser's own background
    calls included: what the proxy can bill); `take_bytes()` returns it since the last call. Credentials appear in no log
    line (debug only, masked) and in no exception. Accepted risk: any local process can use the open port while it runs.
    """

    HEAD_LIMIT = 64 * 1024
    UPSTREAM_TIMEOUT_S = 30
    _CONNECT_TARGET = re.compile(r"^[^\s/@]+:\d{1,5}$")

    def __init__(self, upstream_url: str):
        try:
            parts = urlsplit(upstream_url)
            port = parts.port
        except ValueError:
            raise ValueError("relay upstream is not a valid proxy URL") from None
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError(mask(f"relay upstream must be http://[user:pass@]host:port, got scheme {parts.scheme!r}",
                                  [upstream_url]))
        self._upstream = (parts.hostname, port or 80)
        self._auth = None
        if parts.username or parts.password:
            pair = f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
            self._auth = base64.b64encode(pair.encode()).decode()
        self._urls = [upstream_url]
        self._lock = threading.Lock()
        self._socks: set = set()
        self._threads: list = []
        self._listener = None
        self._closed = False
        self.bytes = 0

    def _mask(self, text) -> str:
        return mask(text, self._urls)

    # --- life cycle ---

    def start(self) -> int:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        self._listener = listener
        thread = threading.Thread(target=self._accept_loop, name="relay-accept", daemon=True)
        self._threads.append(thread)
        thread.start()
        return listener.getsockname()[1]

    def take_bytes(self) -> int:
        with self._lock:
            count, self.bytes = self.bytes, 0
        return count

    def close(self) -> None:
        """Stop accepting, close the listener and every open socket, join threads for up to 2 s. Idempotent."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            socks, threads = list(self._socks), list(self._threads)
        if self._listener is not None:
            self._shutdown(self._listener)
        for sock in socks:
            self._shutdown(sock)
        deadline = time.monotonic() + 2
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    @staticmethod
    def _shutdown(sock) -> None:
        for call in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                call()
            except OSError:
                pass

    # --- one connection ---

    def _count(self, n: int) -> None:
        with self._lock:
            self.bytes += n

    def _track(self, sock):
        with self._lock:
            if not self._closed:
                self._socks.add(sock)
                return sock
        self._shutdown(sock)
        raise OSError("relay closed")

    def _untrack(self, sock) -> None:
        with self._lock:
            self._socks.discard(sock)
        self._shutdown(sock)

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                client, _addr = self._listener.accept()
            except OSError:
                return
            thread = threading.Thread(target=self._serve, args=(client,), name="relay-conn", daemon=True)
            with self._lock:
                self._threads = [t for t in self._threads if t.is_alive()]
                self._threads.append(thread)
            thread.start()

    def _read_head(self, sock, *, idle_ok: bool):
        """(head without its blank line, bytes read after it), or None when the peer closed or the head is over the
        limit (HEAD_LIMIT; `ValueError`). `idle_ok`: wait without a limit (a browser's idle connection); else
        UPSTREAM_TIMEOUT_S."""
        buf = b""
        deadline = None if idle_ok else time.monotonic() + self.UPSTREAM_TIMEOUT_S
        sock.settimeout(1.0)
        while True:
            end = buf.find(b"\r\n\r\n")
            if end >= 0:
                if end + 4 > self.HEAD_LIMIT:
                    raise ValueError("head too long")
                return buf[:end], buf[end + 4:]
            if len(buf) >= self.HEAD_LIMIT:
                raise ValueError("head too long")
            try:
                chunk = sock.recv(8192)
            except socket.timeout:
                if self._closed or (deadline is not None and time.monotonic() > deadline):
                    return None
                continue
            if not chunk:
                return None
            buf += chunk

    def _serve(self, client) -> None:
        upstream = None
        try:
            self._track(client)
            try:
                got = self._read_head(client, idle_ok=True)
            except ValueError:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            if got is None:
                return
            head, rest = got
            lines = head.split(b"\r\n")
            words = lines[0].decode("latin-1").split(" ")
            method, target = (words[0], words[1]) if len(words) == 3 and words[2].startswith("HTTP/") else (None, None)
            connect = method == "CONNECT" and self._CONNECT_TARGET.match(target)
            absolute = method is not None and method != "CONNECT" and target[:7].lower() == "http://"
            if not (connect or absolute):
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            try:
                upstream = self._track(socket.create_connection(self._upstream, timeout=self.UPSTREAM_TIMEOUT_S))
            except OSError as exc:
                log.debug("relay upstream not reached: %s", self._mask(f"{type(exc).__name__}: {exc}"))
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                return
            auth = f"Proxy-Authorization: Basic {self._auth}".encode() if self._auth else None
            if connect:
                self._tunnel(client, upstream, target, auth, rest)
            else:
                self._forward(client, upstream, lines, auth, rest)
        except Exception as exc:   # a reset or a closed relay ends one connection, never the relay
            log.debug("relay connection ended: %s", self._mask(f"{type(exc).__name__}: {exc}"))
        finally:
            if upstream is not None:
                self._untrack(upstream)
            self._untrack(client)

    def _send_upstream(self, upstream, data: bytes) -> None:
        upstream.sendall(data)
        self._count(len(data))

    def _tunnel(self, client, upstream, target: str, auth, rest: bytes) -> None:
        request = [f"CONNECT {target} HTTP/1.1".encode(), f"Host: {target}".encode()]
        self._send_upstream(upstream, b"\r\n".join(request + ([auth] if auth else []) + [b"", b""]))
        got = self._read_head(upstream, idle_ok=False)
        if got is None:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return
        reply, extra = got
        self._count(len(reply) + 4 + len(extra))
        client.sendall(reply + b"\r\n\r\n" + extra)
        status = reply.split(b"\r\n", 1)[0].split(b" ")
        if len(status) > 1 and status[1] == b"200":
            if rest:
                self._send_upstream(upstream, rest)
            self._pipe(client, upstream)

    def _forward(self, client, upstream, lines, auth, rest: bytes) -> None:
        kept = [line for line in lines[1:]
                if line.split(b":", 1)[0].strip().lower() not in (b"proxy-authorization", b"proxy-connection", b"connection")]
        head = [lines[0]] + kept + ([auth] if auth else []) + [b"Connection: close"]
        self._send_upstream(upstream, b"\r\n".join(head) + b"\r\n\r\n" + rest)
        self._pipe(client, upstream)

    def _pipe(self, client, upstream) -> None:
        """Copy bytes both ways until either side closes (or the relay does)."""
        client.settimeout(None)
        upstream.settimeout(None)
        poller = select.poll()   # not select.select: it fails on a descriptor of 1024 or more (a long-lived worker)
        socks = {client.fileno(): client, upstream.fileno(): upstream}
        for fd in socks:
            poller.register(fd, select.POLLIN)
        while not self._closed:
            try:
                events = poller.poll(500)
            except (OSError, ValueError):
                return
            for fd, _event in events:
                sock = socks[fd]
                data = sock.recv(65536)
                if not data:
                    return
                if sock is upstream:
                    self._count(len(data))
                    client.sendall(data)
                else:
                    self._send_upstream(upstream, data)
