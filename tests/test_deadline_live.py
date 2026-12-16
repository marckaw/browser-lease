"""Live hang test of the page deadline: real SeleniumBase and Chrome against a local page that freezes the renderer.

Opt-in (`BROWSER_LEASE_LIVE=1`), on a dev box with Xvfb and Playwright's Chromium (`playwright install chromium`) and
`pip install -e ".[seleniumbase]"`. Run `memcheck --peak 1024` first (one Chrome, about 1 GB). About 4 minutes.

    BROWSER_LEASE_LIVE=1 pytest tests/test_deadline_live.py -s

Cases (each run three times, `page_deadline_s=15`):

- (a) Playwright hang: the page busy-loops its renderer in its `load` handler; `get()` always reads the page after the
  load (`_wait_ready`, then `content()`), and Playwright's reads never answer.
- (b) Solver hang: a "Just a moment..." page that starts the busy loop `SOLVER_HANG_START_MS` after it loads, so
  `solve_captcha()` (after `SOLVE_AFTER_S`) is the blocked call. Tune the start with `BROWSER_LEASE_LIVE_SOLVER_MS`.

A run passes when `PageDeadline` comes within 30 s of the `get()`, the logged stack names the expected call, no process
of the session's `--user-data-dir` is left, `read_holder()` is None after `close()`, and a second session on the same lock
directory loads a plain page with status 200 in under 30 s. (c) measures real solves' seconds (a challenge that never
clears) against `SOLVE_ALLOWANCE_S`. `BROWSER_LEASE_LIVE_REPORT=<file>` appends one JSON line per run."""
import json
import glob
import logging
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from browser_lease import session as sb

pytestmark = pytest.mark.skipif(os.environ.get("BROWSER_LEASE_LIVE") != "1",
                                reason="live hang test: set BROWSER_LEASE_LIVE=1 (see the module's docstring)")

# Spec S9 said 1 s after DOMContentLoaded. Live, `get()` read the whole page well inside that second, and a 50 ms timer
# still lost the race in 3 of 9 runs (Opus review 12-16). The `load` handler cannot lose it: `get()` reads after the load.
SOLVER_HANG_START_MS = int(os.environ.get("BROWSER_LEASE_LIVE_SOLVER_MS", "4200"))
LIMIT_S = 15
FREEZE = "for(;;){}"
PAGES = {
    "/plain": (200, "<!doctype html><title>Plain</title><body><p>A plain page with some text.</p></body>"),
    "/hang": (200, "<!doctype html><title>Hang</title><body><p>Text before the freeze.</p><script>"
                   f"window.addEventListener('load',()=>{{{FREEZE}}})"
                   "</script></body>"),
    "/challenge-hang": (403, "<!doctype html><title>Just a moment...</title><body><p>Checking your browser.</p><script>"
                             f"window._cf_chl_opt={{}};setTimeout(()=>{{{FREEZE}}},{SOLVER_HANG_START_MS})</script></body>"),
    "/challenge": (403, "<!doctype html><title>Just a moment...</title><body><p>Checking your browser.</p><script>"
                        "window._cf_chl_opt={};</script></body>"),
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = PAGES.get(self.path.split("?")[0], (404, "<title>404</title><p>none</p>"))
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append((record.levelno, record.getMessage()))

    def text(self, minimum=logging.INFO):
        return "\n".join(m for level, m in self.messages if level >= minimum)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def capture():
    handler, logger = Capture(), logging.getLogger("browser_lease")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


def report(record: dict) -> None:
    print("LIVE", json.dumps(record))
    path = os.environ.get("BROWSER_LEASE_LIVE_REPORT")
    if path:
        with open(path, "a") as out:
            out.write(json.dumps(record) + "\n")


def session_on(directory, profile, **kwargs):
    lock = sb.HostLock("live", directory=directory)
    return sb.BrowserSession("live", lock=lock, engine="seleniumbase", user_data_dir=profile, **kwargs)


def leaks(before: set) -> list:
    """Launch folders made since `before` and Xvfb displays of this process still running."""
    folders = set(glob.glob(os.path.join(tempfile.gettempdir(), "browser-lease-sb-*"))) - before
    xvfb = [pid for pid, (ppid, _start, cmd) in sb._proc_table().items() if ppid == os.getpid() and cmd.startswith("Xvfb")]
    return sorted(folders) + xvfb


def launch_folders() -> set:
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "browser-lease-sb-*")))


def hung_run(site, tmp_path, capture, case, path, n, expect):
    directory, profile = tmp_path / "lock", tmp_path / "profile"
    folders = launch_folders()
    session = session_on(directory, profile, page_deadline_s=LIMIT_S, challenge_wait_s=20)
    started = time.monotonic()
    try:
        with pytest.raises(sb.PageDeadline) as raised:
            session.get(site + path)
        elapsed = time.monotonic() - started
        stack = capture.text(logging.WARNING)
        assert session.page is None and session.lock.held
        assert (session.deadlines, session.errors) == (1, 1)
    finally:
        session.close()
    leftover = sorted(sb._chrome_tree(str(profile)))
    assert sb.read_holder(directory) is None
    other = session_on(directory, tmp_path / "profile2", challenge_wait_s=5)
    second = time.monotonic()
    try:
        status = other.get(site + "/plain").status_code
    finally:
        other.close()
    second_s = time.monotonic() - second
    left_over = leaks(folders)
    named = [call for call in expect if call in stack]
    report({"case": case, "run": n, "deadline_s": round(elapsed, 1), "message": str(raised.value), "stack_names": named,
            "leftover": leftover, "leaks": left_over, "second_status": status, "second_s": round(second_s, 1),
            "solver_start_ms": SOLVER_HANG_START_MS if case == "b" else None})
    assert elapsed < LIMIT_S + 30, f"deadline came {elapsed:.0f} s after the get"
    assert named, f"the stack names none of {expect}:\n{stack}"
    assert not leftover, f"processes left on the profile: {leftover}"
    assert not left_over, f"launch folders or displays left: {left_over}"
    assert (status, second_s < 30) == (200, True)


@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_frozen_page_hangs_playwrights_read_and_the_deadline_frees_it(site, tmp_path, capture, n):
    hung_run(site, tmp_path, capture, "a", "/hang", n, expect=("playwright/sync_api",))


@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_frozen_page_hangs_the_solver_and_the_deadline_frees_it(site, tmp_path, capture, n):
    hung_run(site, tmp_path, capture, "b", "/challenge-hang", n, expect=("solve_captcha",))


def test_real_solves_stay_inside_the_allowance(site, tmp_path, capture):
    session = session_on(tmp_path / "lock", tmp_path / "profile", challenge_wait_s=6)
    try:
        read = session.get(site + "/challenge")
    finally:
        session.close()
    seconds = [float(line.rsplit("took ", 1)[1].split()[0]) for _lvl, line in capture.messages if "challenge solve for" in line
               and "took " in line]
    report({"case": "c", "challenged": read.challenged, "solve_s": seconds, "allowance_s": sb.SOLVE_ALLOWANCE_S})
    assert seconds and max(seconds) < sb.SOLVE_ALLOWANCE_S
