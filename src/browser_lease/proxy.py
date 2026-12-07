"""Proxy helpers for the browser session and for plain `requests` clients. Standard library only.

What is here: the proxy URL lookup, credential masking for logs, the Playwright and `requests` forms of a proxy, and the
monthly usage tally (requests, bytes, throttled answers per slot, source and kind). What stays with the caller: its
on/off, slot and retry settings, and where the tally is stored (through `UsageTally`).

Proxy URLs: one file per slot, `proxy_url_<slot>.txt` (the whole URL, credentials included; keep it mode 600), in
`~/.config/browser-lease/` (override: argument `directory`, or env `BROWSER_LEASE_PROXY_DIR`). Env
`BROWSER_LEASE_PROXY_URL_<slot>` beats the file. Rotation or a sticky session lives in the URL; nothing here is
vendor-specific.

A proxy URL carries credentials, so every message that could contain one goes through `mask`.
"""
from __future__ import annotations

import json
import logging
import os
import re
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
