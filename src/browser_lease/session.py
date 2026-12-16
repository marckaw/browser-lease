"""One browser per host (Camoufox, invisible-playwright or SeleniumBase), shared by every client on it in order of priority.

**The host lock.** One browser is open per host at a time (about 1.7 GB while open). Every client runs as the same
user, so the lock lives in that user's `~/.local/state/browser-lease/` (override: argument `directory`, or env
`BROWSER_LEASE_DIR`). Kernel `flock` locks only, so a killed holder never leaves a stale lock (the kernel drops a dead
process's locks; Python's file descriptors are not inherited by the browser process):

- `browser.lock`: held by whoever has the browser open.
- `priority-<rank>.lock`: the waiting flag of rank 1 and up (ranks run 0 to `MAX_RANK`). A client holds its rank's
  flag from the moment it asks until it releases the browser, through any yield. A client sees a flag above its own
  rank and gives way: a holder closes its browser before its next page; a waiting client does not take the browser.
  Rank 0 raises no flag, since nobody yields to it.

`holder.json` names the current holder (client, pid, priority, engine, since) for people reading the host; nothing trusts it.

**Yield and resume.** `BrowserSession.get` calls `checkpoint()` before each page. When a higher-ranked client is
waiting, `checkpoint` closes the browser, releases the browser lock (keeping its own flag, so no lower rank slips in),
waits until every higher rank is done, reopens and returns; the page is then loaded in the new browser, so nothing in
flight is lost. A waiting client waits at most one page gap plus one page load for a lower-ranked holder. A client
driving `session.page` itself must call `checkpoint()` before each page.

**The exit check.** With `proxy_url` and `exit_countries`, `get()` reads each page host's own Cloudflare trace
(`https://<host>/cdn-cgi/trace`: `ip=`, `loc=`) in the browser before the first page of that host in a launch, and
relaunches (new exits on a rotating proxy) when the country is not allowed, up to `exit_tries` launches, then raises
`ExitNotAllowed`. On a rotating proxy the exit is per destination host (stable within a browser), so a read of another
host (cloudflare.com, ipify) says nothing about the page's own exit. A host whose country cannot be read (no trace: a
non-Cloudflare host; a network error) is `unknown` and its page loads (fail open). A proxied browser also gets
`locale="en-US"`: Camoufox's `geoip=True` otherwise draws the browser language at random from the exit country's
speakers, which is why some challenges come in other languages.

**Engines.** `engine="camoufox"` (default), `engine="invisible"` (invisible-playwright, `pip install
browser-lease[invisible]`) or `engine="seleniumbase"`. The invisible engine needs a sticky proxy exit (or none) and gives
no request sizes.

The `seleniumbase` engine (`pip install browser-lease[seleniumbase]`) runs SeleniumBase's Pure CDP Mode: it launches
Playwright's own Chromium (a Chrome for Testing build; `playwright install chromium`; the client's Playwright version
picks it) headed on its own `Xvfb` display (apt install xvfb), sandbox off, and Playwright is attached over CDP, so
`session.page` is a Playwright page.
`get()` navigates with Playwright, as the other engines, and on a Cloudflare challenge ("Just a moment") calls
SeleniumBase's `solve_captcha()` after `SOLVE_AFTER_S` seconds. Not SeleniumBase's own `goto`: while it runs, Playwright's
route handlers cannot, so with a context-wide `route` every request stays paused and the load times out (live check
12-13: 60 s, nothing routed; `page.goto` 0.2 s). `solve_captcha()` works with such a route. A proxy runs through a local relay on `127.0.0.1` (`proxy.Relay`) that
adds the credentials, so none reaches a command line or a file; `bytes` is then the relay's count both ways (what the
proxy can bill), not response sizes. The launch briefly sets `sys.argv`, `DISPLAY` and `TMPDIR` process-wide (one thread
per session, as always), so no caller flag reaches SeleniumBase and Chrome's scratch folders land in the launch folder.

**Page deadline.** With a driver (the `seleniumbase` engine), no page read can hold the host lock for ever. `get()` runs
under a wall-clock watchdog whose limit `BrowserSession.page_limit_s()` derives from the session's own waits: navigation
and its reload retries, the challenge waits with their solves (`SOLVE_ALLOWANCE_S` each), the load wait, `settle_s`, the
blank re-reads and one more challenge wait, times `DEADLINE_FACTOR`, plus `DEADLINE_MARGIN_S`. When it fires, a thread
cancels SeleniumBase's pending tasks (a blocked CDP call never answers on its own) and kills Chrome; `get()` then
shuts the session's browser and raises `PageDeadline`, the session still holding the lock. The exit trace reads run under
`deadline(EXIT_READ_LIMIT_S)`, and a client that reads `session.page` after `get()` wraps those reads in
`with session.deadline(seconds):`. Not bounded: lock waits, launches, `close()`, other engines, a client's own reads
outside `deadline()`.

Playwright's sync objects belong to the thread that made them: open, use and close a session in one thread.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import math
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from . import proxy as proxy_lib
from .chrome import Xvfb

log = logging.getLogger("browser_lease")

DIR_ENV = "BROWSER_LEASE_DIR"
DEFAULT_DIR = Path.home() / ".local" / "state" / "browser-lease"
ENGINES = ("camoufox", "invisible", "seleniumbase")
CHALLENGE_TITLES = ("just a moment", "attention required", "ddos-guard")   # Cloudflare; DDoS-Guard (any case)
# Challenge scripts, whatever the page's language: Cloudflare's; DDoS-Guard's (its interstitial loads them from this path,
# a cleared page does not: live capture, Base #17 "2.1 live checks")
CHALLENGE_MARKERS = ("_cf_chl_opt", "/.well-known/ddos-guard/js-challenge/")
# A DDoS-Guard page that asks for a manual check; it never clears by itself, so the wait is skipped (lower case).
MANUAL_CHECK_MARKERS = ("could not verify your browser automatically",)
GONE_CODES = (404, 410)
EXIT_TRACE_PATH = "/cdn-cgi/trace"   # served by every Cloudflare-fronted host, unchallenged
PROXY_LOCALE = "en-US"
NAVIGATION_TIMEOUT_MS = 60_000
# A read while a cleared challenge reloads the page fails ("the page is navigating"); it is tried again this often.
NAVIGATING_RETRIES = 5
# A document with no visible body text is a read before the page loaded, not the page, whatever its title (seen: 150
# and 187 characters of HTML with no title; a 1,035-character titled `<head>` with no `<body>`, Base #19). `get()` waits
# and reads it again this many times (`BLANK_WAIT_MS` apart), then reports `blank`.
BLANK_RETRIES = 3
BLANK_WAIT_MS = 1000
BLANK_STATUS = 502   # `status_code` of a blank document: never a 200 a client could store as a pass
# The body's visible text. Not `inner_text("body")`: that waits for a body a document may never get.
BODY_TEXT_JS = "() => document.body ? document.body.innerText : ''"
POLL_S = 0.5
# `seleniumbase` engine: a challenge may clear by itself, so the solver runs only after this many seconds (the live checks
# counted a challenge at 4 s), at most `SOLVES` times per wait. A page is read after its `load` event, up to `READY_WAIT_S`.
SOLVE_AFTER_S = 4
SOLVES = 2
READY_WAIT_S = 30
SB_LANG = "en-US"
CHROME_KILL_WAIT_S = 5.0
# The page deadline (`seleniumbase` engine; see `BrowserSession.page_limit_s`): one `solve_captcha()` is allowed this long
# (its own sleeps total about 0.2 s; the rest is element finds with their own timeouts), the sum of every wait a page may
# take is scaled by `DEADLINE_FACTOR`, then `DEADLINE_MARGIN_S` is added for the retries the sum leaves out.
SOLVE_ALLOWANCE_S = 30
DEADLINE_FACTOR = 1.25
DEADLINE_MARGIN_S = 60
EXIT_READ_LIMIT_S = 120   # one exit trace read (`_gate`)
WATCHDOG_JOIN_S = 10      # how long `disarm()` waits for a firing watchdog's browser kill
ABORT_REPEAT_S = 5        # after a deadline fires, SeleniumBase's tasks are cancelled again this often until the body ends
# Ranks run from 0 (yields to everyone, raises no flag) to MAX_RANK.
MAX_RANK = 9


class BrowserBusy(Exception):
    """The host's browser was not free within the wait allowed."""


class LowMemory(Exception):
    """The host has less MemAvailable than the session needs."""


class ExitNotAllowed(Exception):
    """Every launch of the session exited outside `exit_countries` for the page's host (`exit_tries` of them). Raised by
    `get()`. The browser is shut but the session still holds the host lock: the caller closes the session (or calls
    `get()` again, which launches again)."""


class PageDeadline(Exception):
    """A page (`get()`) or a read inside `deadline()` ran past its wall-clock limit. The browser was killed and shut, and
    the session still holds the host lock (as after `ExitNotAllowed`): the next `get()` launches again, `close()`
    releases the lock. Counted in `errors` and `deadlines`."""


def lock_dir() -> Path:
    return Path(os.environ.get(DIR_ENV) or DEFAULT_DIR)


def mem_available_mb(meminfo: str = "/proc/meminfo") -> float | None:
    """MemAvailable (not MemFree, which counts reclaimable cache as used) in MB, or None when unreadable."""
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class _Flock:
    """One open file description of a lock file; `flock` locks on separate opens exclude each other, even in one
    process."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.held = False

    def try_lock(self, shared: bool = False) -> bool:
        try:
            fcntl.flock(self.fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        self.held = True
        return True

    def unlock(self) -> None:
        if self.held:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.held = False

    def close(self) -> None:
        self.unlock()
        os.close(self.fd)


class HostLock:
    """The host-wide browser lock for one client. `client` names it (for `holder.json`); `priority` is its rank, 0 to
    `MAX_RANK`. A waiting client preempts any holder of a lower rank."""

    def __init__(self, client: str, *, priority: int = 0, directory=None, poll_s: float = POLL_S,
                 clock=time.monotonic, sleep=time.sleep, engine: str = "camoufox"):
        self.client = client
        self.engine = engine   # named in holder.json; a BrowserSession sets it to its own
        self.priority = int(priority)
        if not 0 <= self.priority <= MAX_RANK:
            raise ValueError(f"priority must be 0 to {MAX_RANK}")
        self.directory = Path(directory) if directory else lock_dir()
        self._poll_s, self._clock, self._sleep = poll_s, clock, sleep
        self._browser = None
        self._flags = {}   # rank -> _Flock, for every rank this client may raise or must watch

    @property
    def held(self) -> bool:
        return self._browser is not None and self._browser.held

    def _open(self) -> None:
        if self._browser is None:
            self._browser = _Flock(self.directory / "browser.lock")
            self._flags = {rank: _Flock(self.directory / f"priority-{rank}.lock")
                           for rank in range(max(self.priority, 1), MAX_RANK + 1)}

    def _own_flag(self):
        return self._flags.get(self.priority) if self.priority else None

    def priority_waiting(self) -> bool:
        """A client of a higher rank wants (or has) the browser. Always False for the top rank."""
        self._open()
        for rank, flag in self._flags.items():
            if rank <= self.priority:
                continue
            if flag.try_lock(shared=True):
                flag.unlock()
            else:
                return True
        return False

    def acquire(self, timeout_s: float | None = None) -> None:
        """Take the browser, waiting up to `timeout_s` (None: no limit); raises BrowserBusy on timeout. A client
        that raised its flag keeps it until `release()`, through a timeout only if it held it before."""
        self._open()
        if self.held:
            return
        deadline = None if timeout_s is None else self._clock() + timeout_s
        flag = self._own_flag()
        raised_here = flag is not None and not flag.held
        if raised_here:
            self._wait(lambda: flag.try_lock(), deadline)

        def take() -> bool:
            if self.priority_waiting() or not self._browser.try_lock():
                return False
            if self.priority_waiting():   # a higher rank asked while we were taking it: let it go first
                self._browser.unlock()
                return False
            return True
        try:
            self._wait(take, deadline)
        except BaseException:
            if raised_here:
                flag.unlock()
            raise
        self._write_holder()

    def _wait(self, attempt, deadline) -> None:
        while not attempt():
            if deadline is not None and self._clock() >= deadline:
                holder = read_holder(self.directory)
                raise BrowserBusy(f"browser busy ({holder.get('client') if holder else 'unknown holder'})")
            self._sleep(self._poll_s)

    def _write_holder(self) -> None:
        try:
            record = {"client": self.client, "pid": os.getpid(), "priority": self.priority,
                      "engine": self.engine, "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            (self.directory / "holder.json").write_text(json.dumps(record) + "\n")
        except OSError as exc:
            log.warning("holder.json not written: %s", exc)

    def release(self, keep_flag: bool = False) -> None:
        """Give up the browser; `keep_flag` (a yield) keeps this client's place ahead of lower ranks."""
        if self._browser is None:
            return
        if self._browser.held:
            try:
                (self.directory / "holder.json").write_text("")
            except OSError:
                pass
        self._browser.unlock()
        flag = self._own_flag()
        if flag is not None and not keep_flag:
            flag.unlock()

    def close(self) -> None:
        if self._browser is not None:
            self.release()
            self._browser.close()
            for flag in self._flags.values():
                flag.close()
            self._browser, self._flags = None, {}


class _Watchdog:
    """One timer thread for one stretch of work. `arm(limit_s, on_fire, again)` starts a daemon thread that waits
    `limit_s`, calls `on_fire`, then `again` (when given) every `ABORT_REPEAT_S` until disarmed; `disarm()` stops it and
    returns True when it fired (after `on_fire` has returned or `WATCHDOG_JOIN_S` passed). One lock decides the race: work
    that ends as the timer fires is either finished or expired, never both."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._fired = False
        self._finished = False

    def arm(self, limit_s: float, on_fire, again=None) -> None:
        def run() -> None:
            if self._stop.wait(limit_s):
                return
            with self._lock:
                if self._finished:
                    return
                self._fired = True
            try:
                on_fire()
            except Exception as exc:   # the browser is gone or going whatever this says
                log.warning("page deadline: on_fire failed: %s", exc)
            while again is not None and not self._stop.wait(ABORT_REPEAT_S):
                try:
                    again()
                except Exception as exc:
                    log.warning("page deadline: repeat failed: %s", exc)
        self._thread = threading.Thread(target=run, name="browser-lease-watchdog", daemon=True)
        self._thread.start()

    def disarm(self) -> bool:
        with self._lock:
            self._finished = True
            fired = self._fired
        self._stop.set()
        if self._thread is not None:
            self._thread.join(WATCHDOG_JOIN_S if fired else None)
        return fired


def read_holder(directory=None) -> dict | None:
    """Who holds the browser now, or None when it is free. Takes nothing."""
    directory = Path(directory) if directory else lock_dir()
    probe = _Flock(directory / "browser.lock")
    try:
        if probe.try_lock(shared=True):
            return None
        try:
            record = json.loads((directory / "holder.json").read_text() or "null")
        except (OSError, ValueError):
            record = None
        return record if isinstance(record, dict) else {}
    finally:
        probe.close()


def _forget_exit_ip() -> None:
    """Camoufox 0.5.9 caches the exit IP per process, keyed by the proxy URL (`camoufox.ip.public_ip`), so on a
    rotating proxy every relaunch would reuse the first exit's time zone and locale. An internal: skipped
    when a later version drops it."""
    try:
        from camoufox import ip
        clear = getattr(ip.public_ip, "cache_clear", None)
        if clear is not None:
            clear()
    except Exception as exc:
        log.debug("exit IP cache not cleared: %s", exc)


def _documents_only(route) -> None:
    """Playwright route handler: let documents through, abort every other request."""
    if route.request.resource_type == "document":
        route.continue_()
    else:
        route.abort()


def country_of(ip: str) -> str | None:
    """The ISO country of `ip` from Camoufox's local GeoIP database (offline, no proxy bytes), or None."""
    try:
        from camoufox.geolocation import get_geolocation
        return get_geolocation(ip).locale.region or None
    except Exception as exc:
        log.debug("country of %s not read: %s", ip, exc)
        return None


def launch_invisible(options: dict):
    """Start invisible-playwright with `options`; returns (close, page), same contract as `launch_camoufox`. Always runs
    on a profile directory (a temporary one, removed on close, when `profile_dir` is not set), so the launch returns a
    `BrowserContext` on one code path. Its engine pings a launch counter on GitHub at every launch; no pref stops it
    (Base #17 "2.1 live checks")."""
    try:
        from invisible_playwright.sync_api import InvisiblePlaywright
    except ImportError as exc:
        raise RuntimeError("engine 'invisible' needs: pip install browser-lease[invisible]") from exc
    options = dict(options)
    temp = None
    if not options.get("profile_dir"):
        temp = tempfile.mkdtemp(prefix="browser-lease-invisible-")
        options["profile_dir"] = temp

    def cleanup() -> None:
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
    manager = None
    try:
        Path(options["profile_dir"]).mkdir(parents=True, exist_ok=True)
        manager = InvisiblePlaywright(**options)
        context = manager.__enter__()
        try:
            page = context.pages[0] if context.pages else context.new_page()
        except BaseException:
            try:
                manager.__exit__(None, None, None)
            except Exception as exc:
                log.warning("browser close after a failed start: %s", proxy_lib.mask(f"{type(exc).__name__}: {exc}"))
            raise
    except BaseException:
        cleanup()
        raise

    def close() -> None:
        try:
            manager.__exit__(None, None, None)
        finally:
            cleanup()
    return close, page


class _SeleniumDriver:
    """What `get()` needs of a SeleniumBase launch: its solver and the relay's byte count. Navigation stays with
    Playwright (see the module's "Engines")."""

    def __init__(self, sb, relay, profile: str | None = None):
        self._sb, self._relay, self._profile = sb, relay, profile

    def solve(self) -> None:
        self._sb.solve_captcha()

    def abort(self, fired_at: int | None = None) -> None:
        """Called from the watchdog's thread when a page ran past its deadline. Never raises. Two steps, each guarded:
        cancel the tasks SeleniumBase's event loop has now (killing Chrome alone leaves a blocked CDP call waiting for an
        answer that never comes: `Connection.send` awaits with no timeout, and the loop then sleeps in `select`;
        `call_soon_threadsafe` wakes it, and the cancelled task makes `run_until_complete` raise `CancelledError` in the
        browser's thread), then SIGKILL the Chrome tree at once (Playwright's calls then fail as the target closes). The
        tasks are the ones listed now, not "all tasks when the callback runs": an idle loop runs the callback at its next
        use, and would cancel `close()`'s own `aclose()`. The watchdog repeats `cancel_pending()` until the body ends: a
        CDP call sent between the listing and the kill is not listed, and its answer never comes.

        `fired_at` (`_boot_ticks()` when the deadline fired): a process started after it is spared. A fire whose work
        outlasts `WATCHDOG_JOIN_S` lets `get()` shut and relaunch first; on a fixed `user_data_dir` the scan would
        otherwise find, and kill, the new Chrome."""
        self.cancel_pending()
        try:
            pid = getattr(getattr(self._sb, "driver", None), "_process_pid", 0) or 0
            tree = _chrome_tree(self._profile, [pid])
            if fired_at is not None:
                spared = {p for p, start in tree.items() if start > fired_at}
                if spared:
                    log.warning("page deadline: %d process(es) started after the fire spared (a relaunch)", len(spared))
                tree = {p: start for p, start in tree.items() if p not in spared}
            _kill_survivors(tree, wait_s=0)
        except Exception as exc:
            log.warning("page deadline: chrome not killed: %s", exc)

    def cancel_pending(self) -> None:
        """Cancel, in the loop's own thread, the tasks SeleniumBase's event loop has now (see `abort()`). Never raises."""
        try:
            loop = self._sb.loop
            tasks = list(asyncio.all_tasks(loop))

            def cancel() -> None:
                for task in tasks:
                    task.cancel()
            loop.call_soon_threadsafe(cancel)
        except Exception as exc:
            log.warning("page deadline: event loop not cancelled: %s", exc)

    def take_bytes(self) -> int:
        return self._relay.take_bytes() if self._relay is not None else 0


@contextlib.contextmanager
def _launch_environment(display: str, tmpdir: str):
    """For the call only: no caller flag in `sys.argv` (SeleniumBase reads its options from it), `DISPLAY` at the launch's
    display, `TMPDIR` at the launch folder (Chrome's scratch folders land there). Restored afterwards, also on an error."""
    argv, saved = sys.argv, {name: os.environ.get(name) for name in ("DISPLAY", "TMPDIR")}
    sys.argv = [argv[0] if argv else ""]
    os.environ["DISPLAY"], os.environ["TMPDIR"] = display, tmpdir
    try:
        yield
    finally:
        sys.argv = argv
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _proc_table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent pid, start time in ticks, command line) of every process in /proc."""
    table = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            rest = stat.rpartition(")")[2].split()
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            table[int(entry.name)] = (int(rest[1]), int(rest[19]), cmdline)
        except (OSError, ValueError, IndexError):
            continue
    return table


def _chrome_tree(profile: str | None, roots=()) -> dict[int, int]:
    """pid -> start time of the Chrome started on `profile` (by its `--user-data-dir` argument, plus `roots`) and every
    descendant of it, read from /proc. The start time keeps a reused pid from being taken for the same process."""
    table = _proc_table()
    marker = f"--user-data-dir={profile}"
    found = ({pid for pid, (_ppid, _start, cmd) in table.items() if marker in cmd and pid != os.getpid()}
             if profile else set())
    found |= {pid for pid in roots if pid in table}
    grew = True
    while grew:
        children = {pid for pid, (ppid, _start, _cmd) in table.items() if ppid in found and pid != os.getpid()}
        grew = not children <= found
        found |= children
    return {pid: table[pid][1] for pid in found}


def _boot_ticks() -> int:
    """Now, in the unit of /proc's start times: clock ticks since boot."""
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK"))


def _process_alive(pid: int, start: int) -> bool:
    try:
        rest = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        return rest[0] != "Z" and int(rest[19]) == start
    except (OSError, ValueError, IndexError):
        return False


def _kill_survivors(tree: dict[int, int], wait_s: float = CHROME_KILL_WAIT_S) -> None:
    """SIGKILL any process of `tree` still alive `wait_s` after the browser was told to stop."""
    deadline = time.monotonic() + wait_s
    alive = dict(tree)
    while alive:
        alive = {pid: start for pid, start in alive.items() if _process_alive(pid, start)}
        if not alive or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    for pid in alive:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _playwright_chromium(sync_playwright) -> str:
    """The client's Playwright Chromium binary (`chromium.executable_path`), from a Playwright stopped before return.
    `RuntimeError` naming `playwright install chromium` when the file is missing."""
    with sync_playwright() as playwright:
        binary = playwright.chromium.executable_path
    if not os.path.isfile(binary):
        raise RuntimeError(f"Playwright's Chromium not found at {binary}: run playwright install chromium")
    return binary


def launch_seleniumbase(options: dict):
    """Start the `seleniumbase` engine; returns (close, page, driver). `options` (from `BrowserSession.options()`):
    `binary_location` (a Chrome binary; default Playwright's Chromium, `chromium.executable_path`), `proxy_url` (raw; a relay on 127.0.0.1 adds its credentials), `user_data_dir`, then any
    other `sb_cdp.Chrome` keyword (`lang`, `sandbox`, `tzone`, `agent`, `browser_args` ...).

    One launch folder (`TMPDIR` for Chrome; holds the profile unless `user_data_dir` is set), one `Xvfb` display, an
    optional relay. A short-lived Playwright names its Chromium (a sync Playwright running while SeleniumBase starts
    breaks SeleniumBase's event loop, live check 12-13); SeleniumBase launches that Chrome headed on the display; then
    Playwright is attached over CDP and its first page returned. Every keyword SeleniumBase would otherwise read from `sys.argv` is passed explicitly, and
    `sys.argv` is blanked for the call. `close()` runs every step even when one fails; any failure while starting closes
    what has started, then re-raises (a half-started sync Playwright poisons its thread)."""
    try:
        from playwright.sync_api import sync_playwright
        from seleniumbase import sb_cdp
    except ImportError as exc:
        raise RuntimeError("engine 'seleniumbase' needs: pip install browser-lease[seleniumbase]") from exc
    options = dict(options)
    proxy_url = options.pop("proxy_url", None)
    user_data_dir = options.pop("user_data_dir", None)
    binary = options.pop("binary_location", None)
    folder = tempfile.mkdtemp(prefix="browser-lease-sb-")
    profile = str(user_data_dir) if user_data_dir else os.path.join(folder, "profile")
    started = SimpleNamespace(xvfb=None, relay=None, sb=None, playwright=None, browser=None, closed=False)

    def mask(text) -> str:
        return proxy_lib.mask(text, [proxy_url] if proxy_url else None)

    def step(label, call) -> None:
        try:
            call()
        except (Exception, asyncio.CancelledError) as exc:   # a cancelled task (a page deadline's abort) is a failed step
            log.warning("seleniumbase close, %s: %s", label, mask(f"{type(exc).__name__}: {exc}"))

    def close() -> None:
        if started.closed:
            return
        started.closed = True
        tree = {}
        step("process list", lambda: tree.update(_chrome_tree(profile, [getattr(getattr(started.sb, "driver", None),
                                                                              "_process_pid", 0) or 0])))
        if started.browser is not None:
            step("playwright disconnect", started.browser.close)
        if started.playwright is not None:
            step("playwright stop", started.playwright.stop)
        if started.sb is not None:
            step("chrome stop", started.sb.driver.stop)
        step("chrome kill", lambda: _kill_survivors(tree))
        if started.xvfb is not None:
            step("xvfb", started.xvfb.close)
        if started.relay is not None:
            step("relay", started.relay.close)
        step("launch folder", lambda: shutil.rmtree(folder, ignore_errors=True))

    try:
        if binary is None:
            binary = _playwright_chromium(sync_playwright)
        started.xvfb = Xvfb()
        kwargs = {"binary_location": str(binary), "user_data_dir": profile, "headed": True, "xvfb": False,
                  "sandbox": False, "lang": SB_LANG, "proxy": None}
        if proxy_url:
            started.relay = proxy_lib.Relay(proxy_url)
            kwargs["proxy"] = f"127.0.0.1:{started.relay.start()}"
        kwargs.update(options)
        with _launch_environment(started.xvfb.display, folder):
            started.sb = sb_cdp.Chrome(**kwargs)
        started.playwright = sync_playwright().start()
        started.browser = started.playwright.chromium.connect_over_cdp(started.sb.get_endpoint_url())
        try:
            page = started.browser.contexts[0].pages[0]
        except IndexError:
            raise RuntimeError("seleniumbase: the attached Chrome has no page") from None
    except BaseException:
        close()
        raise
    return close, page, _SeleniumDriver(started.sb, started.relay, profile)


def launch_camoufox(options: dict):
    """Start Camoufox with `options`; returns (close, page). Closes the browser itself when the page cannot be made:
    a sync Playwright left running poisons its thread (every later launch fails until the process restarts)."""
    from camoufox.sync_api import Camoufox
    _forget_exit_ip()
    manager = Camoufox(**options)
    target = manager.__enter__()
    try:
        if options.get("persistent_context"):
            page = target.pages[0] if target.pages else target.new_page()
        else:
            page = target.new_page()
    except BaseException:
        try:
            manager.__exit__(None, None, None)
        except Exception as exc:
            log.warning("browser close after a failed start: %s", proxy_lib.mask(f"{type(exc).__name__}: {exc}"))
        raise
    return (lambda: manager.__exit__(None, None, None)), page


class BrowserSession:
    """A browser (Camoufox, invisible-playwright or SeleniumBase) under the host lock. Use as a context manager, or `open()` then `close()`.

    - `engine`: `"camoufox"` (default), `"invisible"` (invisible-playwright; needs a sticky proxy exit; no request
      sizes, so `bytes` stays 0) or `"seleniumbase"` (see the module's "Engines"; needs Xvfb and Playwright's Chromium: a
      proxied launch counts `bytes` from its relay). Anything else raises ValueError. `launcher` overrides the engine's
      launcher; it returns `(close, page)` or `(close, page, driver)`, a driver being what `launch_seleniumbase` returns.
    - `client`: who asks (a name for `holder.json` and the log). `priority`: its rank, 0 to `MAX_RANK`.
    - `proxy_url`: optional full proxy URL; the browser then also gets `geoip=True` (locale and time zone of the exit).
      `restart()` opens a new browser (a new exit IP for a rotating proxy) without giving up the lock.
    - `user_data_dir`: a persistent profile (keeps cookies such as `cf_clearance` between runs); None for a fresh one.
    - `wait_timeout_s`: how long `open()` waits for the lock (None: no limit). `resume_timeout_s`: the same after a
      yield (default no limit: the holder waits for the higher ranks and resumes).
    - `min_mem_mb`: refuse to launch (LowMemory) below this MemAvailable; checked after the lock is held.
    - `count_bytes`: add up every response's headers and body (Playwright `request.sizes()`) into `self.bytes`; the
      network cost of a proxied page, for `proxy.UsageTally`. Engine `seleniumbase` with a proxy: the relay's count of
      every byte to and from the proxy instead (the most it can bill).
    - `blank_check`, `blank_retries`: a page with no visible body text, whatever its title (`blank_check=False`
      turns the check off) is read again up to `blank_retries` times, a second apart, after the page's load; if it is
      still blank, `get()` reports `blank=True` with `status_code` 502 (see `get`). Not applied to a 404 or 410.
    - `on_yield(session)`: called after the browser is given up to a higher rank, before waiting.
    - `exit_countries`: ISO codes the proxy exit may be in, e.g. `("US",)`; None: no check.
      Used with `proxy_url` only. Before the first page of a host in each launch, `get()` reads that host's
      `/cdn-cgi/trace` (~1 KB; fallback when the trace gives an IP but no country: Camoufox's offline GeoIP); a country
      outside the list shuts the browser and relaunches, up to `exit_tries` launches, then `ExitNotAllowed`. An
      unreadable country passes and counts as unknown. `exit_ip` and `exit_country` hold the last host's reading (None
      before the first `get` of a launch); the reads' bytes are in `bytes` when `count_bytes` is set.
    - `page_deadline_s`: engine `seleniumbase` only (a launcher returning a driver with `abort()`). None: each `get()`
      is bounded by `page_limit_s()`; a positive number replaces that limit (tests). Past it the browser is killed and
      `get()` raises `PageDeadline` (see the module's "Page deadline"). Clients pass nothing.
    """

    def __init__(self, client: str, *, priority: int = 0, proxy_url: str | None = None, user_data_dir=None,
                 launch_options: dict | None = None, challenge_wait_s: int = 30, challenge_retries: int = 1,
                 settle_s: float = 0, wait_timeout_s: float | None = None, resume_timeout_s: float | None = None,
                 min_mem_mb: int | None = None, count_bytes: bool = False, on_yield=None, lock: HostLock | None = None,
                 launcher=None, meminfo: str = "/proc/meminfo", exit_countries: tuple[str, ...] | None = None,
                 exit_tries: int = 3, blank_check: bool = True, blank_retries: int = BLANK_RETRIES,
                 engine: str = "camoufox", page_deadline_s: float | None = None):
        if engine not in ENGINES:
            raise ValueError(f"engine must be one of {', '.join(ENGINES)}")
        self.engine = engine
        self.client = client
        self.proxy_url = proxy_url
        self.user_data_dir = Path(user_data_dir) if user_data_dir else None
        self.launch_options = dict(launch_options or {})
        self.challenge_wait_s, self.challenge_retries = int(challenge_wait_s), int(challenge_retries)
        self.settle_s = float(settle_s)
        self.wait_timeout_s, self.resume_timeout_s = wait_timeout_s, resume_timeout_s
        self.min_mem_mb, self.count_bytes, self.on_yield = min_mem_mb, bool(count_bytes), on_yield
        self.lock = lock or HostLock(client, priority=priority)
        self.lock.engine = engine
        self.priority = self.lock.priority
        self._launcher = launcher or {"invisible": launch_invisible, "seleniumbase": launch_seleniumbase,
                                      "camoufox": launch_camoufox}[engine]
        self._driver = None
        self._meminfo = meminfo
        self._bytes_warned = False
        self.exit_countries = tuple(c.upper() for c in exit_countries) if exit_countries else None
        self.exit_tries = max(1, int(exit_tries))
        self.blank_check, self.blank_retries = bool(blank_check), max(0, int(blank_retries))
        self.exit_ip = self.exit_country = None
        self._exits = {}   # host -> (ip, country) read in this launch
        self.exit_checks = self.exit_rejected = self.exit_unknown = 0
        self._close_browser = None
        self.page = None
        self._document_status = None
        self.pages = self.challenged = self.blank = self.errors = self.yields = self.launches = self.bytes = 0
        self.met_challenge = False   # the last `get` found a challenge page at any point, cleared or not
        if page_deadline_s is not None and not page_deadline_s > 0:
            raise ValueError("page_deadline_s must be a positive number of seconds, or None")
        self.page_deadline_s = page_deadline_s
        self._watch = None   # the armed `_Watchdog`, while a page or a `deadline()` body runs
        self.deadlines = 0
        self._closed = False

    # --- life cycle ---

    def options(self) -> dict:
        """Launch options of the engine. Camoufox: headless, humanize, a Windows fingerprint, then the profile and the
        proxy. Invisible: headless, no cursor, no new-tab preload, then the proxy (`locale="en-US"`) and the profile;
        no `geoip`, `os` or `humanize` (invisible-playwright humanizes by default). SeleniumBase: `proxy_url` (raw, for
        the relay) and `user_data_dir` when set; `launch_options` wins (`binary_location` there replaces Playwright's
        Chromium)."""
        if self.engine == "seleniumbase":
            options = {}
            if self.proxy_url:
                options["proxy_url"] = self.proxy_url
            if self.user_data_dir is not None:
                options["user_data_dir"] = str(self.user_data_dir)
            options.update(self.launch_options)
            return options
        if self.engine == "invisible":
            options = {"headless": True, "show_cursor": False, "preload_newtab": False}
            if self.proxy_url:
                options.update(proxy=proxy_lib.playwright_proxy(self.proxy_url), locale=PROXY_LOCALE)
            if self.user_data_dir is not None:
                options["profile_dir"] = str(self.user_data_dir)
            options.update(self.launch_options)
            return options
        options = {"headless": True, "humanize": True, "os": "windows"}
        if self.user_data_dir is not None:
            options.update(persistent_context=True, user_data_dir=str(self.user_data_dir))
        if self.proxy_url:
            options.update(proxy=proxy_lib.playwright_proxy(self.proxy_url), geoip=True, locale=PROXY_LOCALE)
        options.update(self.launch_options)
        return options

    def open(self) -> BrowserSession:
        """Take the host lock (waiting up to `wait_timeout_s`) and launch. On any failure the lock is released."""
        if self._closed:
            raise RuntimeError("session closed")
        if self.page is None:
            self.lock.acquire(self.wait_timeout_s)
            try:
                self._launch()
            except BaseException:
                self.lock.release()
                raise
        return self

    def _launch(self) -> None:
        if self.min_mem_mb:
            free = mem_available_mb(self._meminfo)
            if free is None:  # an unchecked launch risks the OOM killer
                raise LowMemory(f"memory unreadable: cannot check the {self.min_mem_mb} MB needed")
            if free < self.min_mem_mb:
                raise LowMemory(f"low memory: {free:.0f} MB available, {self.min_mem_mb} MB needed")
        if self.user_data_dir is not None:
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self._start()

    def _start(self) -> None:
        launched = self._launcher(self.options())
        self._close_browser, self.page = launched[0], launched[1]
        self._driver = launched[2] if len(launched) > 2 else None
        self.launches += 1
        if self._can_abort():
            log.info("%s page deadline %s s", self.client, self.page_limit_s())
        self._exits, self.exit_ip, self.exit_country = {}, None, None   # a new launch has new exits
        self.page.on("response", self._note_document)
        if self.count_bytes and not self._relay_counts():
            self.page.on("requestfinished", self._count)
            if self.engine == "invisible" and not self._bytes_warned:
                self._bytes_warned = True
                log.warning("engine 'invisible' gives no request sizes: bytes stays 0")

    def _relay_counts(self) -> bool:
        """The bytes come from the launch's relay (a proxied driver launch), not from request sizes."""
        return self._driver is not None and bool(self.proxy_url) and self.count_bytes

    def _take_driver_bytes(self) -> None:
        if self._relay_counts():
            try:
                self.bytes += int(self._driver.take_bytes())
            except Exception as exc:
                log.debug("relay bytes not read: %s", self.mask(f"{type(exc).__name__}: {exc}"))

    def _read_exit(self, origin: str) -> tuple[str | None, str | None]:
        """(ip, country) of this browser's exit to `origin`, from that host's own trace; each None when unreadable.
        Loads with `page.goto` directly: `get` would call `checkpoint` and recurse."""
        page = self.page
        try:
            # A host without a trace answers a full 404 page (481 KB with its subresources, measured on
            # one such host); only the trace document itself is allowed through.
            page.route("**/*", _documents_only)
            try:
                reply = page.goto(origin + EXIT_TRACE_PATH, wait_until="domcontentloaded",
                                  timeout=NAVIGATION_TIMEOUT_MS)
                if reply is not None and reply.status != 200:
                    return None, None
                text = self._settled(lambda: page.inner_text("body"))
            finally:
                page.unroute("**/*", _documents_only)
            fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        except Exception as exc:
            log.debug("exit trace of %s not read: %s", origin, self.mask(f"{type(exc).__name__}: {exc}"))
            return None, None
        ip, country = fields.get("ip") or None, (fields.get("loc") or "").strip().upper() or None
        if ip and not country:
            country = country_of(ip)
        return ip, country

    def _gate(self, url: str) -> None:
        """Gate a page on its host's exit country. Runs in `get()` before the page, once per host per
        launch. Raises ExitNotAllowed, browser shut, after `exit_tries` launches outside `exit_countries`."""
        if not (self.exit_countries and self.proxy_url):
            return
        parts = urlsplit(url)
        host = parts.hostname
        if not host or parts.scheme not in ("http", "https"):
            return
        origin = f"https://{parts.netloc.rpartition('@')[2]}"
        for attempt in range(1, self.exit_tries + 1):
            if self.page is None:
                self._start()
            if host in self._exits:
                self.exit_ip, self.exit_country = self._exits[host]
                return
            with self._armed("read", EXIT_READ_LIMIT_S, host):   # raises PageDeadline; `_read_exit` swallows its own errors
                reading = self._read_exit(origin)
            self.exit_ip, self.exit_country = reading
            self._take_driver_bytes()
            self._exits[host] = reading
            self.exit_checks += 1
            if self.exit_country is None:
                self.exit_unknown += 1
                log.info("exit to %s: country unknown (ip %s), proceeding", host, self.exit_ip or "?")
                return
            if self.exit_country in self.exit_countries:
                return
            self.exit_rejected += 1
            log.info("exit %s %s rejected for %s (try %d of %d)", self.exit_ip or "?", self.exit_country, host, attempt,
                     self.exit_tries)
            self._shut()
        raise ExitNotAllowed(f"{self.exit_tries} launches exited outside {', '.join(self.exit_countries)} for {host}")

    def _note_document(self, response) -> None:
        """The status of the main frame's latest document: after a challenge clears, the page's own, not the 403 the
        challenge was served with (otherwise a cleared page reads as 403)."""
        try:
            if response.request.is_navigation_request() and response.frame == self.page.main_frame:
                self._document_status = response.status
        except Exception as exc:   # a response whose frame is gone must not break the page
            log.debug("document status not read: %s", exc)

    def _count(self, request) -> None:
        try:
            sizes = request.sizes()
            self.bytes += int(sizes.get("responseBodySize", 0)) + int(sizes.get("responseHeadersSize", 0))
        except Exception as exc:   # a request whose sizes are gone (page navigated) must not break the page
            log.debug("request size not read: %s", exc)

    def _shut(self) -> None:
        self._take_driver_bytes()
        close, self._close_browser, self.page, self._driver = self._close_browser, None, None, None
        if close is not None:
            try:
                close()
            except Exception as exc:
                log.warning("browser close failed: %s", self.mask(f"{type(exc).__name__}: {exc}"))

    def restart(self) -> None:
        """Close the browser and open a new one, keeping the lock (a new exit IP on a rotating proxy). Unlike `open()`
        and `checkpoint()`, it does not release the lock when the launch fails: the caller closes the session."""
        self._shut()
        self._launch()

    def checkpoint(self) -> bool:
        """Call before each page. When a higher-ranked client is waiting: close the browser, release the browser lock
        (keeping this client's own flag), wait for the higher ranks to finish, take the lock and reopen. True when it
        yielded."""
        if self.page is None:
            self.open()
            return False
        if not self.lock.priority_waiting():
            return False
        log.info("%s yields the browser to a higher-priority client", self.client)
        self._shut()
        self.lock.release(keep_flag=True)
        self.yields += 1
        if self.on_yield is not None:
            try:
                self.on_yield(self)
            except Exception as exc:
                log.warning("on_yield failed: %s", exc)
        self.lock.acquire(self.resume_timeout_s)
        try:
            self._launch()
        except BaseException:
            self.lock.release()
            raise
        log.info("%s resumed the browser", self.client)
        return True

    def close(self) -> None:
        """Close the browser and release the lock. Idempotent."""
        if self._closed:
            return
        self._closed = True
        try:
            self._shut()
        finally:
            self.lock.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    def mask(self, text) -> str:
        return proxy_lib.mask(text, [self.proxy_url] if self.proxy_url else None)

    # --- pages ---

    def _settled(self, read):
        """`read()`, tried again after the load while the page is navigating: a cleared challenge reloads the page,
        and a read in between fails (seen on a real page: 3 tries of 3)."""
        for attempt in range(NAVIGATING_RETRIES + 1):
            try:
                return read()
            except Exception as exc:
                if "navigat" not in str(exc).lower() or attempt == NAVIGATING_RETRIES:
                    raise
                try:
                    self.page.wait_for_load_state("domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
                except Exception as wait_exc:   # the next read decides
                    log.debug("load state not reached: %s", wait_exc)
                self.page.wait_for_timeout(500)

    def is_challenged(self) -> bool:
        """The page is a challenge (Cloudflare or DDoS-Guard): by title, or by its challenge script whatever the
        language."""
        title = (self._settled(self.page.title) or "").strip().lower()
        if title.startswith(CHALLENGE_TITLES):
            return True
        html = self._settled(self.page.content)
        return any(marker in html for marker in CHALLENGE_MARKERS)

    def _is_blank(self) -> bool:
        """No visible body text, whatever the title: the read came before the page's own load (a titled `<head>`
        still streaming counts). A titleless text page (an IP echo, `text/plain`) has text, so it is not blank; a
        challenge page with no text is a challenge, not blank, so it is waited out."""
        if not self.blank_check or (self._settled(lambda: self.page.evaluate(BODY_TEXT_JS)) or "").strip():
            return False
        return not self.is_challenged()

    def _read_page(self) -> tuple[str, bool]:
        """(html, blank) of a page found blank: waited for and checked again up to `blank_retries` times."""
        for _attempt in range(self.blank_retries):
            try:
                self.page.wait_for_load_state("load", timeout=NAVIGATION_TIMEOUT_MS)
            except Exception as exc:   # the next read decides
                log.debug("load state not reached: %s", exc)
            self.page.wait_for_timeout(BLANK_WAIT_MS)
            if not self._is_blank():
                return self._settled(self.page.content), False
        return self._settled(self.page.content), True

    def _site_status(self, reply):
        """The main frame's latest document status, else the navigation's own."""
        if self._document_status is not None:
            return self._document_status
        return reply.status if reply is not None else None

    def _manual_check(self) -> bool:
        """The challenge page asks for a manual check (DDoS-Guard): the browser will not solve it."""
        text = (self._settled(lambda: self.page.evaluate(BODY_TEXT_JS)) or "").lower()
        return any(marker in text for marker in MANUAL_CHECK_MARKERS)

    def _poll_challenge(self, seconds: int) -> bool:
        """True when the page is still a challenge after up to `seconds` of waiting, or at once for a manual check."""
        waited = 0
        while self.is_challenged():
            self.met_challenge = True
            if waited >= seconds or self._manual_check():
                return True
            self.page.wait_for_timeout(1000)
            waited += 1
        return False

    def _wait_out_challenge(self) -> bool:
        """True when the page is still a challenge after the wait. The challenge solves itself in the browser, except a
        manual check, which is reported at once (the `challenge_retries` reloads still run).

        With a driver (engine `seleniumbase`): after `SOLVE_AFTER_S` seconds a Cloudflare challenge ("Just a moment")
        gets `driver.solve()`, then `challenge_wait_s` to clear; still a challenge, it is solved once more (`SOLVES` in
        all) and waited on again. Any other challenge is only waited on, as without a driver."""
        if self._driver is None or self.challenge_wait_s <= 0:
            return self._poll_challenge(self.challenge_wait_s)
        first = min(SOLVE_AFTER_S, self.challenge_wait_s)
        if not self._poll_challenge(first):
            return False
        if self._manual_check():
            return True
        title = (self._settled(self.page.title) or "").strip().lower()
        if not title.startswith("just a moment"):
            return self._poll_challenge(self.challenge_wait_s - first)
        for _solve in range(SOLVES):
            self._solve()
            if not self._poll_challenge(self.challenge_wait_s):
                return False
        return True

    def _solve(self) -> None:
        """One `driver.solve()`; a solver that raises counts as a solve and the wait goes on."""
        host, started = urlsplit(self.page.url).hostname, time.monotonic()
        try:
            self._driver.solve()
        except Exception as exc:
            log.warning("challenge solve failed: %s", self.mask(f"{type(exc).__name__}: {exc}"))
        log.info("challenge solve for %s took %.1f s", host, time.monotonic() - started)

    def _wait_ready(self) -> None:
        """With a driver: wait up to `READY_WAIT_S` for the document to finish loading (`readyState` complete: its `load`
        event), then read anyway (live check: a page read at `domcontentloaded` was often still empty)."""
        if self._driver is None:
            return
        try:
            self.page.wait_for_load_state("load", timeout=READY_WAIT_S * 1000)
        except Exception as exc:   # read what is there
            log.debug("load state not reached: %s", exc)

    # --- the page deadline ---

    def _can_abort(self) -> bool:
        return self._driver is not None and callable(getattr(self._driver, "abort", None))

    def page_limit_s(self) -> float:
        """The wall-clock limit of one `get()`, in seconds (`page_deadline_s` when set). With a driver (the
        `seleniumbase` engine), over the waits the page may take:

        - `nav` = the navigation timeout; `wait` = `SOLVE_AFTER_S + SOLVES * (SOLVE_ALLOWANCE_S + challenge_wait_s)` (a
          challenge wait, solves included; without a driver `challenge_wait_s`); `ready` = `READY_WAIT_S`; `blank` =
          `blank_retries * (nav + BLANK_WAIT_MS)` when `blank_check`, else 0.
        - sum = `nav + wait + challenge_retries * (nav + wait) + ready + settle_s + blank + wait` (the last `wait`: a
          re-read that reaches a challenge).
        - limit = `ceil(DEADLINE_FACTOR * sum + DEADLINE_MARGIN_S)`. The navigating retries are not counted; the margin
          covers them. Measured on the driver at the call, so ask after `open()`."""
        if self.page_deadline_s is not None:
            return self.page_deadline_s
        nav = NAVIGATION_TIMEOUT_MS / 1000
        driver = self._driver is not None
        wait = (SOLVE_AFTER_S + SOLVES * (SOLVE_ALLOWANCE_S + self.challenge_wait_s)) if driver else self.challenge_wait_s
        ready = READY_WAIT_S if driver else 0
        blank = self.blank_retries * (nav + BLANK_WAIT_MS / 1000) if self.blank_check else 0
        total = nav + wait + self.challenge_retries * (nav + wait) + ready + self.settle_s + blank + wait
        return math.ceil(DEADLINE_FACTOR * total + DEADLINE_MARGIN_S)

    def _expire(self, limit_s: float, host: str, driver, thread_id: int) -> None:
        """The watchdog thread: say where the browser thread is blocked, then kill the browser (only processes started
        before now: see `_SeleniumDriver.abort()`)."""
        fired_at = _boot_ticks()
        log.warning("page deadline: %s over %g s; killing the browser", host, limit_s)
        frame = sys._current_frames().get(thread_id)
        if frame is not None:
            log.warning("page deadline: the browser thread is at\n%s", self.mask("".join(traceback.format_stack(frame))))
        driver.abort(fired_at)

    @contextlib.contextmanager
    def _armed(self, label: str, limit_s: float, host: str | None = None):
        """The body under the watchdog (`label`: "page" or "read"). A body that ran past `limit_s`, whatever it did (raised
        an `Exception` or the abort's `CancelledError`, or returned), ends with the browser shut, `errors` and `deadlines`
        + 1 and `PageDeadline`, from the body's exception if any; a `KeyboardInterrupt` or `SystemExit` is counted the same
        but passes unchanged. Otherwise exceptions pass unchanged. No driver with
        `abort()`: the body runs unarmed."""
        if not self._can_abort():
            yield
            return
        if self._watch is not None:
            raise RuntimeError("a page deadline is already armed")
        if host is None:
            try:
                host = urlsplit(self.page.url).hostname
            except Exception:
                host = None
        host = host or "?"
        driver, thread_id = self._driver, threading.get_ident()
        watch = self._watch = _Watchdog()
        watch.arm(limit_s, lambda: self._expire(limit_s, host, driver, thread_id), getattr(driver, "cancel_pending", None))
        failure = None
        try:
            yield
        except BaseException as exc:
            failure = exc
        fired = watch.disarm()
        self._watch = None
        if not fired:
            if failure is not None:
                raise failure
            return
        self._shut()
        self.errors += 1
        self.deadlines += 1
        if failure is not None and not isinstance(failure, (Exception, asyncio.CancelledError)):
            raise failure   # Ctrl-C or SystemExit: the caller is stopping, not reading a page that failed
        raise PageDeadline(self.mask(f"{label} over {limit_s:g} s: {host}")) from failure

    def deadline(self, seconds: float):
        """A context manager: `with session.deadline(60): ...` bounds the body's wall-clock time as `get()` is bounded (see
        the module's "Page deadline"), for a client that reads `session.page` itself after `get()`. Past `seconds` the
        browser is killed and shut, `errors` and `deadlines` are counted and `PageDeadline` is raised (message `read over
        <seconds> s: <host>`). `RuntimeError` when a deadline is already armed (a programming error). Without a driver the
        body runs unarmed."""
        return self._armed("read", seconds)

    def get(self, url: str, params=None, **_):
        """Load a page after `checkpoint()`. Returns a `requests`-like object (`status_code`, `text`, `content`,
        `headers`, `url`) plus `challenged` and `site_status`: status 403 while still challenged after the wait and
        the reloads, 404 or 410 as the site answered, else 200 (redirects the browser followed are not exposed).
        `site_status` is the main frame's latest document status: a cleared challenge's page, not its 403.
        `blank` is True (and `status_code` 502) for a document with no title and no visible body text that stayed so
        after `blank_retries` re-reads: not the page, and not a pass. A 404 or 410 is never blank.
        With `exit_countries` set, may raise `ExitNotAllowed` (no page loaded; the session holds the lock, no browser).
        With a driver, may raise `PageDeadline` (the page, or an exit trace read, ran past its wall-clock limit:
        `page_limit_s()`; the browser is killed and shut, the session holds the lock, and the next `get()` launches
        again)."""
        if params:
            url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
        self.checkpoint()
        self._gate(url)
        self.pages += 1
        self._document_status = None
        self.met_challenge = False
        try:
            with self._armed("page", self.page_limit_s(), urlsplit(url).hostname):
                reply = self.page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
                blocked = self._wait_out_challenge()
                for _attempt in range(self.challenge_retries if blocked else 0):
                    self.page.reload(wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
                    blocked = self._wait_out_challenge()
                    if not blocked:
                        break
                self._wait_ready()
                if self.settle_s and not blocked:
                    self.page.wait_for_timeout(int(self.settle_s * 1000))
                html = self._settled(self.page.content)
                site_status = self._site_status(reply)
                blank = False
                if not blocked and site_status not in GONE_CODES and self._is_blank():
                    html, blank = self._read_page()
                    if not blank and self.is_challenged():   # the re-read reached a challenge, not the page
                        blocked = self._wait_out_challenge()
                        html = self._settled(self.page.content)
                    site_status = self._site_status(reply)   # the re-read may be a later document's
                    blank = blank and site_status not in GONE_CODES
                final_url = self.page.url
        except PageDeadline:   # counted by `_armed`
            raise
        except Exception:
            self.errors += 1
            raise
        finally:
            self._take_driver_bytes()
        status = 403 if blocked else (site_status if site_status in GONE_CODES else BLANK_STATUS if blank else 200)
        self.challenged += blocked
        self.blank += blank
        if blank:
            log.info("blank document from %s (%d characters, no body text): not a page", urlsplit(url).hostname, len(html))
        return SimpleNamespace(status_code=status, text=html, content=html.encode(), headers={}, url=final_url,
                               challenged=blocked, blank=blank, site_status=site_status)

    def counts(self) -> dict:
        return {"pages": self.pages, "challenged": self.challenged, "blank": self.blank, "errors": self.errors,
                "yields": self.yields, "launches": self.launches, "bytes": self.bytes, "exit_checks": self.exit_checks,
                "exit_rejected": self.exit_rejected, "exit_unknown": self.exit_unknown, "deadlines": self.deadlines}
