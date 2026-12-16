"""An escalation ladder for pages a plain browser is turned away from.

For each page the ladder tries rungs in order: `home` (Camoufox from this host's own address), then `proxy` (Camoufox
through a proxy, up to `Policy.proxy_tries` tries, each on a new browser so a rotating proxy gives a new exit). What
the caller does before the ladder (plain HTTP, another browser) stays the caller's; the ladder starts where
`start_rung` says.

**Route memory.** Each domain's working rung is remembered and used directly; a remembered rung that fails walks on
down the ladder; the full ladder is walked again after `Policy.rewalk_days`.

**Re-limit.** A page counts as blocked when every counted try was blocked (the caller's `classify` decides); a "not
found", a thin page, a proxy or network error and a low-memory refusal never count. `Policy.streak` blocked pages in a
row re-limit the domain, unless its pass rate over `guard_days` is at least `guard_pass_rate` with `guard_min_tries`
tries or more (a streak by chance). A re-limited domain is retried on the first page wanted after `retry_days[0]`
days, then `retry_days[1]` after a failed retry, then `retry_days[2]` days (and every `retry_days[-1]` after that); a
pass lifts the limit.

**Not tried:** low memory (`LowMemory`: no route change, no count), a busy browser, a proxy refused by
`ProxyRung.refusal()` (a switch, a monthly cap) or by `ExitNotAllowed`. The page is then left refused for the caller to
try again later.

**Read ahead.** `ReadAhead` keeps the reads a batch makes on a background thread, so the next `fetch` of the same URL
takes its read once instead of walking the ladder again.

Storage is the caller's: `RouteStore` is a protocol; `SqliteRouteStore` implements it on SQLite.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit

from . import proxy as proxy_lib
from .session import ENGINES, BrowserBusy, ExitNotAllowed, LowMemory, PageDeadline

log = logging.getLogger("browser_lease")

HOME, PROXY = "home", "proxy"
RUNGS = (HOME, PROXY)
OUTCOMES = ("passed", "blocked", "not_found", "thin", "error")
OUTCOME_ORDER = ("passed", "not_found", "thin", "blocked", "error")   # a page's outcome is its tries' best
KIND = "page"                    # the kind a proxied try is tallied under
TITLE_CHARS = 80                 # of a blocked or thin page's title, kept in its try's detail
LOW_MEMORY = "browser unavailable (low memory)"
AHEAD_TTL_S = 2 * 3600
READ_LIMIT_S = 60                # wall-clock limit of the reads after `get()` (document, extract), via `session.deadline`


@dataclass(frozen=True)
class Policy:
    """The ladder's numbers."""

    rewalk_days: int = 30          # a remembered rung is trusted this long, then the ladder is walked again
    streak: int = 5                # blocked pages in a row that re-limit a domain
    guard_days: int = 30           # the pass-rate window that can overrule a streak
    guard_min_tries: int = 10      # fewer counted tries than this: the guard cannot overrule
    guard_pass_rate: float = 0.2   # at least this pass rate over the window keeps the domain unlimited
    retry_days: tuple[int, ...] = (7, 14, 30)   # wait before each retry of a re-limited domain; the last repeats
    proxy_tries: int = 3           # tries on the proxy rung, each on a new browser


@dataclass
class Read:
    """One page through the ladder."""

    url: str
    status: int | None = None
    title: str = ""
    text: str = ""
    html: str = ""
    rung: str | None = None
    outcome: str | None = None   # passed, blocked, not_found, thin, error; None when nothing was tried
    error: str | None = None
    low_memory: bool = False
    tries: list[dict] = field(default_factory=list)   # one dict per try: rung, outcome, exit, bytes, seconds, engine
    extracted: object = None
    ahead: bool = False          # read by a batch before the caller asked
    change: str | None = None    # what the page changed in the route memory: "passed", "relimited" or None

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


@dataclass
class Route:
    """What is remembered about one domain. Times are UTC."""

    domain: str
    rung: str | None = None        # the rung that passed last, or None
    walked_at: datetime | None = None
    limited_at: datetime | None = None
    retry_at: datetime | None = None
    retry_step: int = 0


@dataclass
class Try:
    """One try on one rung, as a store records it."""

    fetch_id: str
    domain: str
    url: str
    rung: str
    outcome: str
    exit_ip: str | None = None
    exit_country: str | None = None
    nbytes: int = 0
    seconds: float = 0.0
    detail: str | None = None
    session: str = "rotating"
    engine: str | None = None


@dataclass
class ProxyRung:
    """The proxy rung's settings. `url` is the proxy URL or a function returning it (None: no proxy here).
    `refusal()` returns why the rung is not tried now (a switch, a monthly cap), or None. `tally` (a `UsageTally`)
    records each proxied try under `slot` and `source`. `exit_countries` goes to the session factory."""

    url: str | Callable[[], str | None] | None = None
    refusal: Callable[[], str | None] | None = None
    tally: proxy_lib.UsageTally | None = None
    slot: int | str = 1
    source: str = "ladder"
    exit_countries: tuple[str, ...] | None = None

    def resolve(self) -> str | None:
        return self.url() if callable(self.url) else self.url


class RouteStore(Protocol):
    """Where routes and tries are kept. Times are UTC `datetime`s."""

    def route(self, domain: str) -> Route | None: ...

    def limited_routes(self) -> list[Route]:
        """Every route that is re-limited (limited or not yet due)."""

    def save_pass(self, domain: str, rung: str, renew_walk: bool, now: datetime) -> None:
        """Remember `rung` for the domain and lift any limit; set the walk date only when `renew_walk`."""

    def save_tried(self, domain: str, now: datetime) -> None:
        """A domain tried with no pass and no limit yet: note it (rung None, walked now)."""

    def save_relimit(self, domain: str, now: datetime, retry_at: datetime) -> None:
        """Limit the domain until `retry_at` and add one to its retry step."""

    def record_try(self, try_: Try) -> None:
        """Record one try. The try carries its engine (`try_.engine`; None when the session named none)."""

    def page_outcomes(self, domain: str, limit: int) -> list[str]:
        """The latest pages' outcomes, newest first: "passed" when a try of the page passed, "blocked" when every
        counted try was blocked; pages with neither are left out."""

    def pass_rate(self, domain: str, since: datetime) -> tuple[int, int]:
        """(passed, counted) tries since `since`; counted are passes and blocks."""


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class SqliteRouteStore:
    """`RouteStore` on SQLite. `connect()` returns a context manager that yields a connection (the store commits its
    own writes). Table names are arguments; `schema()` gives the DDL to create both. Times are `YYYY-MM-DD HH:MM:SS`
    UTC text."""

    def __init__(self, connect: Callable, routes: str = "browser_routes", tries: str = "browser_tries"):
        for name in (routes, tries):
            if not _NAME.match(name):
                raise ValueError(f"not a table name: {name!r}")
        self._connect, self.routes, self.tries = connect, routes, tries

    def schema(self) -> str:
        engines = ", ".join(f"'{name}'" for name in ENGINES)
        return f"""CREATE TABLE IF NOT EXISTS {self.routes} (
  domain        TEXT PRIMARY KEY,
  rung          TEXT CHECK (rung IN ('home', 'proxy')),
  walked_at     TEXT NOT NULL,
  limited_at    TEXT,
  retry_at      TEXT,
  retry_step    INTEGER NOT NULL DEFAULT 0 CHECK (retry_step >= 0),
  updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS {self.tries} (
  id        INTEGER PRIMARY KEY,
  domain    TEXT NOT NULL,
  url       TEXT NOT NULL,
  fetch_id  TEXT NOT NULL,
  rung      TEXT NOT NULL CHECK (rung IN ('home', 'proxy')),
  session   TEXT NOT NULL DEFAULT 'rotating' CHECK (session IN ('rotating', 'sticky')),
  outcome   TEXT NOT NULL CHECK (outcome IN ('passed', 'blocked', 'not_found', 'thin', 'error')),
  exit_ip   TEXT,
  bytes     INTEGER NOT NULL DEFAULT 0,
  seconds   REAL,
  detail    TEXT,
  tried_at  TEXT NOT NULL DEFAULT (datetime('now')),
  exit_country TEXT,
  engine    TEXT CHECK (engine IN ({engines}))
);
CREATE INDEX IF NOT EXISTS idx_{self.tries}_domain ON {self.tries}(domain, tried_at);
"""

    _COLUMNS = "domain, rung, walked_at, limited_at, retry_at, retry_step"

    @staticmethod
    def _route(row) -> Route:
        return Route(domain=row[0], rung=row[1], walked_at=_parse(row[2]), limited_at=_parse(row[3]),
                     retry_at=_parse(row[4]), retry_step=int(row[5] or 0))

    def route(self, domain: str) -> Route | None:
        with self._connect() as conn:
            row = conn.execute(f"SELECT {self._COLUMNS} FROM {self.routes} WHERE domain = ?", (domain,)).fetchone()
        return self._route(row) if row else None

    def limited_routes(self) -> list[Route]:
        with self._connect() as conn:
            rows = conn.execute(f"SELECT {self._COLUMNS} FROM {self.routes} WHERE limited_at IS NOT NULL").fetchall()
        return [self._route(row) for row in rows]

    def save_pass(self, domain: str, rung: str, renew_walk: bool, now: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO {self.routes} (domain, rung, walked_at, limited_at, retry_at, retry_step) "
                f"VALUES (?, ?, ?, NULL, NULL, 0) ON CONFLICT(domain) DO UPDATE SET rung = excluded.rung, "
                f"walked_at = CASE WHEN ? THEN excluded.walked_at ELSE {self.routes}.walked_at END, limited_at = NULL, "
                f"retry_at = NULL, retry_step = 0, updated_at = datetime('now')",
                (domain, rung, _stamp(now), int(renew_walk)))
            conn.commit()

    def save_tried(self, domain: str, now: datetime) -> None:
        with self._connect() as conn:
            conn.execute(f"INSERT INTO {self.routes} (domain, rung, walked_at) VALUES (?, NULL, ?)",
                         (domain, _stamp(now)))
            conn.commit()

    def save_relimit(self, domain: str, now: datetime, retry_at: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO {self.routes} (domain, rung, walked_at, limited_at, retry_at, retry_step) "
                f"VALUES (?, NULL, ?, ?, ?, 1) ON CONFLICT(domain) DO UPDATE SET limited_at = excluded.limited_at, "
                f"retry_at = excluded.retry_at, retry_step = {self.routes}.retry_step + 1, updated_at = datetime('now')",
                (domain, _stamp(now), _stamp(now), _stamp(retry_at)))
            conn.commit()

    def record_try(self, try_: Try) -> None:
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO {self.tries} (domain, url, fetch_id, rung, session, outcome, exit_ip, exit_country, "
                f"bytes, seconds, detail, engine) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (try_.domain, try_.url, try_.fetch_id, try_.rung, try_.session, try_.outcome, try_.exit_ip,
                 try_.exit_country, int(try_.nbytes), round(try_.seconds, 1), try_.detail, try_.engine))
            conn.commit()

    def page_outcomes(self, domain: str, limit: int) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(f"SELECT fetch_id, outcome FROM {self.tries} WHERE domain = ? ORDER BY id DESC",
                                (domain,)).fetchall()
        pages: dict[str, set[str]] = {}
        for fetch_id, outcome in rows:
            pages.setdefault(fetch_id, set()).add(outcome)
        out = []
        for outcomes in pages.values():
            if "passed" in outcomes:
                out.append("passed")
            elif outcomes & {"not_found", "thin"}:
                continue
            elif "blocked" in outcomes:
                out.append("blocked")
            if len(out) >= limit:
                break
        return out

    def pass_rate(self, domain: str, since: datetime) -> tuple[int, int]:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT SUM(outcome = 'passed'), SUM(outcome IN ('passed', 'blocked')) FROM {self.tries} "
                f"WHERE domain = ? AND tried_at >= ?", (domain, _stamp(since))).fetchone()
        return int(row[0] or 0), int(row[1] or 0)


class ReadAhead:
    """Reads made on a background thread, kept for the next `fetch` of the same URL. Inside `reading()` on a thread,
    a ladder's reads are kept here (and `take` returns nothing on that thread: the prefetch reads afresh); on any
    other thread `take` hands a kept read over once, unless it is older than `ttl_s`."""

    def __init__(self, ttl_s: float = AHEAD_TTL_S, clock: Callable[[], float] = time.monotonic):
        self.ttl_s, self._clock = ttl_s, clock
        self._kept: dict[str, tuple[float, Read]] = {}
        self._guard = threading.Lock()
        self._thread = threading.local()

    @contextmanager
    def reading(self) -> Iterator[list[Read]]:
        """Ladder reads on this thread go to the store; yields the reads kept."""
        self._thread.kept = []
        try:
            yield self._thread.kept
        finally:
            del self._thread.kept

    def keep(self, read: Read) -> None:
        kept = getattr(self._thread, "kept", None)
        if kept is None:
            return
        read.ahead = True
        with self._guard:
            self._kept[read.url] = (self._clock(), read)
        kept.append(read)

    def take(self, url: str, extract: Callable | None = None) -> Read | None:
        """The read kept for `url` (taken once), unless stale, or missing what `extract` asks for."""
        if getattr(self._thread, "kept", None) is not None:
            return None
        with self._guard:
            found = self._kept.pop(url, None)
            now = self._clock()
            for key in [k for k, (at, _) in self._kept.items() if now - at > self.ttl_s]:
                del self._kept[key]
        if found is None or now - found[0] > self.ttl_s:
            return None
        read = found[1]
        if extract is not None and read.passed and read.extracted is None:
            return None
        return read

    def clear(self) -> None:
        with self._guard:
            self._kept.clear()


def default_domain_of(url: str) -> str:
    """The host of `url`, lower case, without "www."."""
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def default_document(session) -> tuple[str, str, str]:
    """(title, visible text, html) of the session's loaded page."""
    page = session.page
    return page.title(), page.inner_text("body"), page.content()


class Ladder:
    """The rung walk for one kind of page.

    - `store`: a `RouteStore`.
    - `session_factory(proxy_url, exit_countries)`: a `BrowserSession`-like object (a context manager with `get`,
      `restart`, `page`, `bytes`, `mask`, and optionally `exit_ip`, `exit_country` and `engine`); `proxy_url` is None on the
      home rung.
    - `classify(reply, title, text)`: one try's outcome, one of `OUTCOMES`.
    - `document(session)`: (title, text, html) of the loaded page; default reads them from `session.page`.
    - `domain_of(url)`: the domain a route is kept for; default the host without "www.".
    - `proxy`: a `ProxyRung`, or None for a ladder with the home rung only.
    - `read_ahead`: a `ReadAhead`, or None.
    - `now` and `clock`: UTC time and a monotonic clock, for tests.
    """

    def __init__(self, store: RouteStore, *, session_factory: Callable, classify: Callable,
                 document: Callable | None = None, policy: Policy = Policy(), domain_of: Callable | None = None,
                 proxy: ProxyRung | None = None, read_ahead: ReadAhead | None = None,
                 now: Callable[[], datetime] = _now, clock: Callable[[], float] = time.monotonic):
        self.store, self.session_factory, self.classify = store, session_factory, classify
        self.document = document or default_document
        self.policy, self.domain_of = policy, domain_of or default_domain_of
        self.proxy, self.read_ahead = proxy, read_ahead
        self._now, self._clock = now, clock

    # --- the route list ---

    def limited(self, domain: str, now: datetime | None = None) -> bool:
        """Re-limited and its retry not yet due."""
        found = self.store.route(domain)
        if not found or not found.limited_at:
            return False
        return found.retry_at is None or (now or self._now()) < found.retry_at

    def start_rung(self, url: str, now: datetime | None = None, assume_browser: Callable | None = None) -> str | None:
        """The rung a page on this domain starts at, skipping what the caller tries first: its remembered rung while
        the walk is fresh; `home` for a domain whose retry is due, or one `assume_browser(domain)` says needs a
        browser that has no rung yet; None (the caller's own first tries) otherwise, or when the domain is
        re-limited."""
        domain = self.domain_of(url)
        now = now or self._now()
        found = self.store.route(domain)
        wanted = bool(assume_browser and assume_browser(domain))
        if found:
            if found.limited_at:
                return None if self.limited(domain, now) else HOME
            if found.rung and found.walked_at and now - found.walked_at < timedelta(days=self.policy.rewalk_days):
                return found.rung
            return HOME if not found.rung and wanted else None
        return HOME if wanted else None

    def relimited(self, now: datetime | None = None) -> dict[str, datetime | None]:
        """Domains held under a limit now: {domain: when the next retry is due}."""
        now = now or self._now()
        return {route.domain: route.retry_at for route in self.store.limited_routes()
                if route.retry_at is None or now < route.retry_at}

    def pass_rate(self, domain: str, now: datetime | None = None) -> tuple[int, int]:
        """(passed, counted) tries for the domain over `guard_days`."""
        return self.store.pass_rate(domain, (now or self._now()) - timedelta(days=self.policy.guard_days))

    def streak_relimits(self, domain: str, now: datetime | None = None) -> bool:
        """`streak` blocked pages in a row, and no pass rate showing the streak was chance."""
        pages = self.store.page_outcomes(domain, self.policy.streak)
        if len(pages) < self.policy.streak or any(outcome != "blocked" for outcome in pages):
            return False
        passed, counted = self.pass_rate(domain, now)
        return counted < self.policy.guard_min_tries or passed / counted < self.policy.guard_pass_rate

    def update_route(self, domain: str, read: Read, walked: bool, retrying: bool,
                     now: datetime | None = None) -> str | None:
        """Fold one page's walk into the route memory; returns what changed ("passed", "relimited"), or None."""
        now = now or self._now()
        found = self.store.route(domain)
        if read.passed:
            self.store.save_pass(domain, read.rung, bool(walked or not found or not found.rung), now)
            return "passed"
        if read.outcome != "blocked":
            return None
        if not (retrying or self.streak_relimits(domain, now)):
            if not found:   # tried, none passed: remembered so its retries are scheduled when the streak comes
                self.store.save_tried(domain, now)
            return None
        days = self.policy.retry_days
        step = found.retry_step if found else 0
        self.store.save_relimit(domain, now, now + timedelta(days=days[min(step, len(days) - 1)]))
        return "relimited"

    # --- the walk ---

    def fetch(self, url: str, *, start: str = HOME, extract: Callable | None = None, retrying: bool | None = None,
              walked: bool = False) -> Read:
        """Read `url` through the ladder from `start`. `extract(session)` also reads something else from the loaded
        page (kept in `Read.extracted`); on a session with `deadline()` it runs inside the try's `READ_LIMIT_S` (60 s,
        shared with the document read), so it must be quick and must not call `session.get()` or `session.deadline()`
        (`RuntimeError`: a deadline is already armed). `walked`: the caller's own first tries were made too (a full walk: the route's
        walk date is renewed). `retrying`: the page is a retry of a re-limited domain (default: the domain is
        re-limited). Never raises."""
        read = Read(url=url)
        try:
            return self._fetch(read, start, extract, retrying, walked)
        except Exception as exc:   # a store or factory fault is the read's error, not the caller's crash
            read.error = f"ladder failed ({proxy_lib.mask(f'{type(exc).__name__}: {exc}')})"
            return read

    def _fetch(self, read: Read, start: str, extract, retrying, walked) -> Read:
        url, domain = read.url, self.domain_of(read.url)
        if self.read_ahead is not None and (ahead := self.read_ahead.take(url, extract)) is not None:
            return ahead
        found = self.store.route(domain)
        if retrying is None:
            retrying = bool(found and found.limited_at)
        proxy_url = self.proxy.resolve() if self.proxy is not None else None
        refusal = self._proxy_refusal(proxy_url)
        fetch_id = uuid.uuid4().hex[:12]
        for rung in RUNGS[RUNGS.index(start):]:
            if rung == PROXY and refusal:
                read.error = f"{read.error}; {refusal}" if read.error else refusal
                break
            rung_url = proxy_url if rung == PROXY else None
            countries = self.proxy.exit_countries if rung == PROXY else None
            try:
                session = self.session_factory(rung_url, countries)
                with session:
                    for attempt in range(self.policy.proxy_tries if rung == PROXY else 1):
                        if attempt:
                            session.restart()
                        if self._try(read, session, rung, domain, fetch_id, extract) in ("passed", "not_found"):
                            break
            except LowMemory as exc:
                read.low_memory, read.error = True, f"{LOW_MEMORY}: {exc}"
                return read
            except BrowserBusy as exc:
                read.error = f"browser busy ({exc})"
                return read
            except ExitNotAllowed as exc:   # not tried, like a refused proxy
                refusal = f"proxy not tried: {exc}"
                read.error = f"{read.error}; {refusal}" if read.error else refusal
                break
            except Exception as exc:   # a launch failure is the rung's error, not the site's answer
                read.error = f"browser failed ({proxy_lib.mask(f'{type(exc).__name__}: {exc}', [rung_url] if rung_url else None)})"
                continue
            if read.passed or read.outcome == "not_found":
                break
        if not read.tries:
            return read
        read.change = self.update_route(domain, read, walked, retrying, self._now())
        if read.change == "relimited":
            read.error = f"{read.error or 'blocked'}; {domain} limited again"
        if self.read_ahead is not None:
            self.read_ahead.keep(read)
        return read

    def _proxy_refusal(self, proxy_url: str | None) -> str | None:
        if self.proxy is None:
            return "no proxy rung configured"
        if self.proxy.refusal is not None and (why := self.proxy.refusal()):
            return why
        if not proxy_url:
            return "no proxy URL"
        return None

    def _tally(self, nbytes: int) -> None:
        if self.proxy is not None and self.proxy.tally is not None:
            self.proxy.tally.record(slot=self.proxy.slot, source=self.proxy.source, kind=KIND, nbytes=nbytes)

    def _try(self, read: Read, session, rung: str, domain: str, fetch_id: str, extract) -> str:
        """One try on an open session; returns its outcome. The page's outcome is its tries' best (`OUTCOME_ORDER`)."""
        started, before = self._clock(), session.bytes
        outcome, detail = "error", None
        exit_ip = exit_country = None
        engine = getattr(session, "engine", None)
        if engine not in ENGINES:   # a custom session-like object: record no engine rather than fail the CHECK
            engine = None
        try:
            reply = session.get(read.url)
            deadline = getattr(session, "deadline", None)   # a session-like object may have none
            with deadline(READ_LIMIT_S) if callable(deadline) else nullcontext():
                title, text, html = self.document(session)
                outcome = self.classify(reply, title, text)
                read.status = reply.site_status
                if outcome == "passed":
                    read.title, read.text, read.html, read.rung = title, text, html, rung
                    if extract is not None:
                        read.extracted = extract(session)
            detail = f"HTTP {reply.site_status}" if reply.site_status else None
            if outcome in ("blocked", "thin"):
                # The page's title tells a challenge from a real page misread as one.
                shown = " ".join((title or "").split())[:TITLE_CHARS]
                detail = "; ".join(part for part in (detail, f"title {shown!r}") if part)
        except (LowMemory, BrowserBusy):
            raise
        except ExitNotAllowed:   # not a try (no page loaded), but its trace reads were proxy data
            self._tally(session.bytes - before)
            raise
        except Exception as exc:   # navigation errors, page crashes
            detail = session.mask(f"{type(exc).__name__}: {exc}")[:300]
            if isinstance(exc, PageDeadline):   # the browser died, even in `extract` after a pass: an error try
                outcome = "error"
                read.title, read.text, read.html, read.rung, read.extracted = "", "", "", None, None
        if rung == PROXY:   # the page host's own exit, read by the session's gate in get() (None: no reading)
            exit_ip, exit_country = getattr(session, "exit_ip", None), getattr(session, "exit_country", None)
        nbytes = session.bytes - before
        seconds = self._clock() - started
        read.outcome = min((o for o in (read.outcome, outcome) if o), key=OUTCOME_ORDER.index)
        read.tries.append({"rung": rung, "outcome": outcome, "exit_ip": exit_ip, "exit_country": exit_country,
                           "bytes": nbytes, "seconds": round(seconds, 1), "engine": engine,
                           **({"detail": detail} if detail else {})})
        unrecorded = None
        try:
            self.store.record_try(Try(fetch_id=fetch_id, domain=domain, url=read.url, rung=rung, outcome=outcome,
                                      exit_ip=exit_ip, exit_country=exit_country, nbytes=nbytes, seconds=seconds,
                                      detail=detail, engine=engine))
        except Exception as exc:   # a store failure changes neither the page's outcome nor the walk (no proxy re-load)
            unrecorded = f"try not recorded ({session.mask(f'{type(exc).__name__}: {exc}')[:300]})"
            log.warning("%s: %s", read.url, unrecorded)   # a passed read's caller may drop read.error
        if rung == PROXY:
            self._tally(nbytes)
        if outcome != "passed":
            read.error = f"{rung} try {len(read.tries)}: {outcome}" + (f" ({detail})" if detail else "")
        if unrecorded:
            read.error = f"{read.error}; {unrecorded}" if read.error else unrecorded
        return outcome
