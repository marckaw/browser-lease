"""A FlareSolverr v1 compatible HTTP server for `request.get`, running one `BrowserSession` under the host lock.

Run: `python -m browser_lease.solver` or `browser-lease-solver` (`--help` lists the flags). Stdlib only.

**Threads.** `ThreadingHTTPServer` answers HTTP. One worker thread owns the `BrowserSession` (Playwright sync objects
belong to one thread) and takes jobs from a queue; a handler waits on its job's `Event`. The worker opens the session
on its first job, keeps it open while jobs arrive and closes it (freeing the host lock) after `idle_s` with none.

**Time budget.** A job's deadline is its arrival plus `maxTimeout`. A job still queued at its deadline fails with
`Timeout` without loading. The session's lock waits are set to the time left minus `RESERVE_S` (floor `FLOOR_S`): the
client's own HTTP timeout is `maxTimeout` plus 10 s.

**Safety.** The server loads any URL a caller sends: bind it to loopback or a private interface, and list the hosts it
may load with `--allow-domain`. Per-request proxies are refused.
"""
from __future__ import annotations

import argparse
import json
import logging
import queue
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import __version__
from . import proxy as proxy_lib
from .session import ENGINES, MAX_RANK, BrowserBusy, BrowserSession, ExitNotAllowed, LowMemory

log = logging.getLogger("browser_lease.solver")

DEFAULT_PORT = 8191   # FlareSolverr's
DEFAULT_TIMEOUT_MS = 60_000
MAX_TIMEOUT_MS = 300_000
RESERVE_S = 30    # kept back from the time left when the session's lock waits are set
FLOOR_S = 5
HANDLER_SLACK_S = 5
MAX_BODY = 1_000_000
ENGINE_MODULES = {"camoufox": "camoufox.sync_api", "invisible": "invisible_playwright.sync_api",
                  "seleniumbase": "seleniumbase"}
ENGINE_EXTRAS = {"camoufox": "pip install browser-lease[camoufox]", "invisible": "pip install browser-lease[invisible]",
                 "seleniumbase": "pip install browser-lease[seleniumbase]"}


class Job:
    """One `request.get` waiting for the worker. `reply` is `(http_code, body)` once `done` is set."""

    def __init__(self, url: str, max_timeout_ms: int, cookies=None, only_cookies: bool = False, clock=time.monotonic):
        self.url, self.cookies, self.only_cookies = url, cookies or [], only_cookies
        self.start_ms = int(time.time() * 1000)
        self.started = clock()
        self.deadline = self.started + max_timeout_ms / 1000
        self.done = threading.Event()
        self.cancelled = False
        self.reply: tuple[int, dict] | None = None
        self.outcome = "error"
        self.met_challenge = False   # the browser met a challenge page, cleared or not (Base #25)


def envelope(status: str, message: str, start_ms: int, solution: dict | None = None) -> dict:
    body = {"status": status, "message": message}
    if solution is not None:
        body["solution"] = solution
    body.update(startTimestamp=start_ms, endTimestamp=int(time.time() * 1000), version=__version__)
    return body


class Solver:
    """The worker thread and its queue. `session_factory()` builds an unopened `BrowserSession` (called on the worker
    thread); `idle_s` is how long the browser stays open with no job."""

    def __init__(self, session_factory, *, idle_s: float = 60.0):
        self.session_factory, self.idle_s = session_factory, idle_s
        self.jobs: queue.Queue = queue.Queue()
        self.session: BrowserSession | None = None
        self.stopping = False
        self.thread = threading.Thread(target=self._run, name="solver-worker", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def submit(self, job: Job) -> None:
        self.jobs.put(job)

    def stop(self) -> None:
        """Finish the job in hand, fail the queued ones without loading, close the browser and stop the worker."""
        self.stopping = True
        self.jobs.put(None)
        self.thread.join()

    # --- worker thread ---

    def _run(self) -> None:
        while True:
            try:
                job = self.jobs.get(timeout=self.idle_s if self.session is not None else None)
            except queue.Empty:
                log.info("idle for %s s: browser closed", self.idle_s)
                self._close()
                continue
            if job is None:
                break
            try:
                self._finish(job)
            finally:
                job.done.set()
        self._close()

    def _close(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            try:
                session.close()
            except Exception as exc:
                log.warning("session close failed: %s", proxy_lib.mask(f"{type(exc).__name__}: {exc}"))

    def _fail(self, job: Job, message: str, outcome: str = "error") -> None:
        job.outcome = outcome
        job.reply = (500, envelope("error", message, job.start_ms))

    def _finish(self, job: Job) -> None:
        if job.cancelled:
            self._fail(job, "Timeout", "timeout")
            return
        if self.stopping:
            self._fail(job, "solver shutting down", "stopped")
            return
        remaining = job.deadline - time.monotonic()
        if remaining <= 0:
            self._fail(job, "Timeout", "timeout")
            return
        try:
            self._solve(job, remaining)
        except BrowserBusy:
            self._close()
            self._fail(job, "browser busy", "busy")
        except (LowMemory, ExitNotAllowed) as exc:
            self._close()
            self._fail(job, str(exc))
        except Exception as exc:   # the browser may be in any state: shut it, the next job launches a new one
            self._close()
            self._fail(job, proxy_lib.mask(f"{type(exc).__name__}: {exc}"))

    def _solve(self, job: Job, remaining: float) -> None:
        budget = max(FLOOR_S, remaining - RESERVE_S)
        if self.session is None:
            self.session = self.session_factory()
        session = self.session
        session.wait_timeout_s = session.resume_timeout_s = budget
        session.open()
        if job.cookies:
            session.page.context.add_cookies([_playwright_cookie(c, job.url) for c in job.cookies])
        try:
            reply = session.get(job.url)
        finally:
            job.met_challenge = session.met_challenge
        if reply.challenged:
            self._fail(job, "challenge not solved", "challenged")
            return
        if reply.blank:
            self._fail(job, "blank document", "blank")
            return
        page = session.page
        solution = {"url": reply.url, "status": reply.site_status or reply.status_code, "headers": {},
                    "response": "" if job.only_cookies else reply.text, "cookies": page.context.cookies(),
                    "userAgent": page.evaluate("navigator.userAgent")}
        job.outcome = "ok"
        job.reply = (200, envelope("ok", "", job.start_ms, solution))


def _playwright_cookie(cookie: dict, url: str) -> dict:
    out = {"name": cookie["name"], "value": cookie["value"]}
    if cookie.get("domain"):
        out.update(domain=cookie["domain"], path=cookie.get("path") or "/")
    else:
        out["url"] = url
    return out


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return not allowed or any(host == d or host.endswith("." + d) for d in allowed)


def _printable(text: str) -> str:
    """`text` with control characters escaped, so a client's bytes cannot drive the terminal reading the log."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


class Handler(BaseHTTPRequestHandler):
    server_version = "browser-lease-solver"

    def log_message(self, *_args) -> None:   # the default writes the request line (a URL can carry tokens)
        pass

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, {"msg": "FlareSolverr is ready!", "version": __version__, "userAgent": ""})
        elif path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"status": "error", "message": "not found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/v1":
            self._send(404, {"status": "error", "message": "not found"})
            return
        start_ms = int(time.time() * 1000)
        self._host = None
        try:
            job = self._parse(start_ms)
        except ValueError as exc:
            log.warning("refused host=%s reason=%s", _printable(self._host or "-"), _printable(str(exc)[:200]))
            self._send(500, envelope("error", str(exc), start_ms))
            return
        self.server.solver.submit(job)
        if not job.done.wait(job.deadline - job.started + HANDLER_SLACK_S):
            job.cancelled = True
            job.outcome = "timeout"
            job.reply = (500, envelope("error", "Timeout", start_ms))
        code, body = job.reply
        log.info("solve host=%s outcome=%s met_challenge=%d %.1fs", urlsplit(job.url).hostname, job.outcome,
                 job.met_challenge, time.monotonic() - job.started)
        self._send(code, body)

    def _parse(self, start_ms: int) -> Job:
        """The request as a `Job`; raises ValueError with the message to send."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError("bad length")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            raise ValueError("request body must be a JSON object") from exc
        url = request.get("url")
        try:
            parts = urlsplit(url) if isinstance(url, str) else None
        except ValueError:     # a malformed IPv6 host: refused below, after cmd and proxy
            parts = None
        self._host = parts.hostname if parts else None   # for the refusal log line; never the query string
        cmd = request.get("cmd")
        if cmd != "request.get":
            raise ValueError(f"cmd {cmd!r} not supported (request.get only)")
        proxy = request.get("proxy")   # Prowlarr sends {} on every request: empty or no url means no proxy
        if proxy and not (isinstance(proxy, dict) and not proxy.get("url")):
            raise ValueError("per-request proxies are not supported")
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("url must be an http or https URL")
        if not host_allowed(parts.hostname, self.server.allow_domains):
            raise ValueError(f"host {parts.hostname} is not allowed")
        timeout_ms = request.get("maxTimeout", DEFAULT_TIMEOUT_MS)
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int | float) or timeout_ms <= 0:
            raise ValueError("maxTimeout must be a positive number of milliseconds")
        cookies = request.get("cookies") or []
        if not isinstance(cookies, list) or not all(
                isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("value"), str)
                for c in cookies):
            raise ValueError("cookies must be a list of {name, value, domain?, path?}")
        job = Job(url, min(timeout_ms, MAX_TIMEOUT_MS), cookies, bool(request.get("returnOnlyCookies")))
        job.start_ms = start_ms
        return job


class SolverServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, solver: Solver, allow_domains: tuple[str, ...] = ()):
        super().__init__(address, Handler)
        self.solver = solver
        self.allow_domains = tuple(d.lower().strip(".") for d in allow_domains)


def check_engine(engine: str) -> None:
    """Exit with the install hint when the engine's package is not importable."""
    try:
        __import__(ENGINE_MODULES[engine])
    except ImportError:
        raise SystemExit(f"engine {engine!r} is not installed: {ENGINE_EXTRAS[engine]}") from None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="browser-lease-solver", description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default="127.0.0.1", help="bind address (loopback or a private interface only)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--engine", choices=ENGINES, default="invisible")
    p.add_argument("--client", default="solver", help="lock client name")
    p.add_argument("--priority", type=int, default=0, help=f"lock rank, 0 to {MAX_RANK}")
    p.add_argument("--profile", default=None, help="persistent profile directory (keeps clearance cookies)")
    p.add_argument("--idle-s", type=float, default=60.0, help="close the browser after this long without a request")
    p.add_argument("--challenge-wait-s", type=int, default=45, help="per load")
    p.add_argument("--min-mem-mb", type=int, default=None)
    p.add_argument("--allow-domain", action="append", default=[], metavar="DOMAIN",
                   help="repeatable; refuse any host that is not one of these or a subdomain (default: any)")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 0 <= args.priority <= MAX_RANK:   # checked here, not on the first job's worker thread
        parser.error(f"--priority must be 0 to {MAX_RANK}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    check_engine(args.engine)

    def factory() -> BrowserSession:
        return BrowserSession(args.client, priority=args.priority, engine=args.engine, user_data_dir=args.profile,
                              challenge_wait_s=args.challenge_wait_s, min_mem_mb=args.min_mem_mb)
    solver = Solver(factory, idle_s=args.idle_s)
    server = SolverServer((args.host, args.port), solver, tuple(args.allow_domain))
    solver.start()

    def stop(_signum, _frame) -> None:   # `shutdown()` blocks until `serve_forever` returns: not from this thread
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("solver %s listening on %s:%s (engine %s, %s)", __version__, args.host, args.port, args.engine,
             "domains: " + ", ".join(args.allow_domain) if args.allow_domain else "any domain")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        solver.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
