"""The page deadline (`seleniumbase` engine): the watchdog, `PageDeadline`, `deadline()`, the exit trace reads and the
ladder's reads. No browser: a fake launcher whose page blocks until the fake driver's `abort()` releases it, then raises
as Playwright does when its target closes. The real hang is in test_deadline_live.py."""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from types import SimpleNamespace

import pytest

from browser_lease import ladder as ladder_mod
from browser_lease import session as sb
from test_ladder import CHALLENGE, PASS, Env, FakeSession
from test_session import FakePage, FakeReply, trace

URL = "https://example.test/page"
CLOSED = "Target page, context or browser has been closed"


class HangPage(FakePage):
    """Blocks in the named call until released (by `abort()`), then raises like a closed target."""

    def __init__(self, log, release, hang=None, **kw):
        super().__init__(log, **kw)
        self.release, self.hang = release, hang
        self.url = "https://example.test/"

    def _block(self, name):
        if self.hang == name:
            self.log.append(("hang", name))
            self.release.wait(15)
            raise RuntimeError(CLOSED)

    def goto(self, url, **kw):
        self._block("goto")
        if self.hang == "after-fire":   # returns normally, but only once the watchdog has fired
            while not (self.session_watch() and self.session_watch()._fired):
                time.sleep(0.01)
            self.log.append(("returned", url))
            self.url = url
            return FakeReply(200)
        return super().goto(url, **kw)

    def title(self):
        self._block("title")
        return super().title()

    def evaluate(self, script):
        self._block("evaluate")
        return super().evaluate(script)


class HangDriver:
    """The driver's part: `abort()` releases the blocked call, as killing Chrome does."""

    def __init__(self, release):
        self.release, self.aborts, self.fired_at = release, 0, None

    def abort(self, fired_at=None):
        self.aborts += 1
        self.fired_at = fired_at
        self.release.set()

    def solve(self):
        pass

    def take_bytes(self):
        return 0


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.log, self.drivers, self.pages = [], [], []

    def make(self, hangs=("goto", None), driver=True, exits=None, **kwargs):
        """One launch per entry of `hangs` (the last repeats): the call that launch's page blocks in."""
        def launch(options):
            hang = hangs[min(len(self.pages), len(hangs) - 1)]
            release = threading.Event()
            page = HangPage(self.log, release, hang, exit=exits)
            page.session_watch = lambda: session._watch
            self.pages.append(page)
            close = lambda: self.log.append(("close", None))  # noqa: E731
            if not driver:
                return close, page
            self.drivers.append(HangDriver(release))
            return close, page, self.drivers[-1]
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        self.addCleanup(lock.close)
        session = sb.BrowserSession("t", lock=lock, engine="seleniumbase", launcher=launch, **kwargs)
        self.addCleanup(session.close)
        return session

    # --- a hung page ---

    def check_a_hang_ends_in_a_deadline(self, hangs):
        session = self.make(hangs=hangs, page_deadline_s=0.5)
        started = time.monotonic()
        with self.assertRaises(sb.PageDeadline) as raised:
            session.get(URL)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(str(raised.exception), "page over 0.5 s: example.test")
        self.assertIsNone(session.page)
        self.assertTrue(session.lock.held)
        self.assertEqual((session.deadlines, session.errors), (1, 1))
        self.assertEqual(session.counts()["deadlines"], 1)
        self.assertEqual([d.aborts for d in self.drivers], [1])
        self.assertIsInstance(self.drivers[0].fired_at, int)   # the fire's time, so a relaunched Chrome is spared
        read = session.get(URL)   # the next get launches again
        self.assertEqual((session.launches, read.status_code), (2, 200))
        self.assertEqual([d.aborts for d in self.drivers], [1, 0])

    def test_a_hung_navigation_raises_page_deadline_and_the_next_get_relaunches(self):
        self.check_a_hang_ends_in_a_deadline(("goto", None))

    def test_a_hung_read_raises_page_deadline_too(self):
        self.check_a_hang_ends_in_a_deadline(("title", None))

    def test_the_deadline_names_the_blocked_call_in_the_log(self):
        session = self.make(hangs=("title",), page_deadline_s=0.3)
        with self.assertLogs("browser_lease", "WARNING") as logged, self.assertRaises(sb.PageDeadline):
            session.get(URL)
        text = "\n".join(logged.output)
        self.assertIn("page deadline: example.test over 0.3 s; killing the browser", text)
        self.assertIn("in title", text)   # the browser thread's stack, ending in the blocked call

    def test_a_body_that_ends_as_the_timer_fires_is_one_deadline(self):
        session = self.make(hangs=("after-fire", None), page_deadline_s=0.3)
        with self.assertRaises(sb.PageDeadline):
            session.get(URL)
        self.assertIn(("returned", URL), self.log)
        self.assertEqual((session.deadlines, session.errors, session.pages), (1, 1, 1))
        self.assertEqual([d.aborts for d in self.drivers], [1])
        self.assertIsNone(session.page)

    def test_a_page_that_finishes_in_time_is_not_a_deadline(self):
        session = self.make(hangs=(None,), page_deadline_s=30)
        before = threading.active_count()
        read = session.get(URL)
        self.assertEqual((read.status_code, session.deadlines, self.drivers[0].aborts), (200, 0, 0))
        self.assertEqual(threading.active_count(), before)   # the timer thread is gone

    def test_a_keyboard_interrupt_passes_through_unchanged(self):
        session = self.make(hangs=(None,), page_deadline_s=30)
        session.open()
        session.page.goto = unittest.mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            session.get(URL)
        self.assertEqual((session.deadlines, self.drivers[0].aborts), (0, 0))
        self.assertIsNone(session._watch)

    def test_a_keyboard_interrupt_after_the_deadline_fired_still_passes_unchanged(self):
        session = self.make(hangs=(None,), page_deadline_s=30)
        session.open()
        with self.assertRaises(KeyboardInterrupt), session.deadline(0.1):
            while not session._watch._fired:
                time.sleep(0.01)
            raise KeyboardInterrupt
        self.assertEqual((session.deadlines, session.errors, session.page), (1, 1, None))   # counted and shut

    def test_a_failure_inside_the_deadline_passes_unchanged_and_counts_once(self):
        session = self.make(hangs=(None,), page_deadline_s=30)
        session.open()
        session.page.goto = unittest.mock.Mock(side_effect=RuntimeError("net::ERR_FAILED"))
        with self.assertRaises(RuntimeError):
            session.get(URL)
        self.assertEqual((session.errors, session.deadlines), (1, 0))

    def test_no_driver_starts_no_watchdog(self):
        session = self.make(hangs=(None,), driver=False, page_deadline_s=0.2)
        counts = []
        session.open()
        real_goto = session.page.goto
        session.page.goto = lambda url, **kw: (counts.append(threading.active_count()), real_goto(url, **kw))[1]
        before = threading.active_count()
        self.assertEqual(session.get(URL).status_code, 200)
        self.assertEqual(counts, [before])
        with session.deadline(5):   # unarmed: the body just runs
            self.assertEqual(threading.active_count(), before)

    # --- the limit ---

    def test_the_limit_for_the_two_clients_settings(self):
        jobs = self.make(hangs=(None,), challenge_wait_s=45, challenge_retries=1, settle_s=0, blank_retries=3)
        jobs.open()
        self.assertEqual(jobs.page_limit_s(), 1054)   # 1.25 * 795 + 60, rounded up
        plantz = self.make(hangs=(None,), challenge_wait_s=20, challenge_retries=0, settle_s=4, blank_retries=3)
        plantz.open()
        self.assertEqual(plantz.page_limit_s(), 667)   # 1.25 * 485 + 60, rounded up

    def test_an_explicit_limit_replaces_the_formula_and_must_be_positive(self):
        self.assertEqual(self.make(page_deadline_s=7).page_limit_s(), 7)
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                self.make(page_deadline_s=bad)

    def test_the_limit_is_logged_once_per_launch(self):
        session = self.make(hangs=(None,), page_deadline_s=9)
        with self.assertLogs("browser_lease", "INFO") as logged:
            session.open()
        self.assertEqual(len([m for m in logged.output if "page deadline 9 s" in m]), 1)

    # --- deadline() ---

    def test_deadline_bounds_a_clients_own_read(self):
        session = self.make(hangs=(None,))
        session.open()
        session.page.hang = "evaluate"
        with self.assertRaises(sb.PageDeadline) as raised, session.deadline(0.3):
            session.page.evaluate(sb.BODY_TEXT_JS)
        self.assertEqual(str(raised.exception), "read over 0.3 s: example.test")
        self.assertEqual((session.deadlines, session.errors, session.page), (1, 1, None))
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)   # the body's own failure

    def test_a_deadline_inside_an_armed_one_is_a_programming_error(self):
        session = self.make(hangs=(None,))
        session.open()
        with session.deadline(30), self.assertRaises(RuntimeError), session.deadline(5):
            pass
        self.assertIsNone(session._watch)

    def test_the_watchdog_decides_the_race_once(self):
        fired = []
        dog = sb._Watchdog()
        dog.arm(0.05, lambda: (time.sleep(0.1), fired.append(1)))
        time.sleep(0.2)
        self.assertTrue(dog.disarm())
        self.assertEqual(fired, [1])   # disarm waited for the kill
        quiet = sb._Watchdog()
        quiet.arm(0.2, lambda: fired.append(2), lambda: fired.append(3))
        self.assertFalse(quiet.disarm())
        time.sleep(0.3)
        self.assertEqual(fired, [1])

    def test_after_firing_the_watchdog_repeats_until_disarmed(self):
        calls = []
        dog = sb._Watchdog()
        with unittest.mock.patch.object(sb, "ABORT_REPEAT_S", 0.05):
            dog.arm(0.01, lambda: calls.append("fire"), lambda: calls.append("again"))
            time.sleep(0.3)
            self.assertTrue(dog.disarm())
        repeats = len(calls)
        time.sleep(0.15)
        self.assertEqual(calls[0], "fire")
        self.assertGreaterEqual(calls.count("again"), 2)
        self.assertEqual(len(calls), repeats)   # nothing after disarm

    def test_a_page_deadline_repeats_the_drivers_cancel_while_the_body_runs(self):
        session = self.make(hangs=(None,), page_deadline_s=0.1)
        session.open()
        cancels = []
        session._driver.cancel_pending = lambda: cancels.append(1)
        session._driver.abort = lambda: None   # the body is not released: it ends on its own
        with unittest.mock.patch.object(sb, "ABORT_REPEAT_S", 0.05), self.assertRaises(sb.PageDeadline), \
                session.deadline(0.1):
            time.sleep(0.4)
        self.assertGreaterEqual(len(cancels), 2)

    # --- the exit trace reads ---

    def test_a_hung_exit_trace_read_raises_page_deadline_not_an_unknown_country(self):
        session = self.make(hangs=("goto", None), proxy_url="http://u:pw@proxy:1", exit_countries=("US",),
                            exits={"example.test": trace("1.2.3.4", "US")})
        with unittest.mock.patch.object(sb, "EXIT_READ_LIMIT_S", 0.4), self.assertRaises(sb.PageDeadline) as raised:
            session.get(URL)
        self.assertEqual(str(raised.exception), "read over 0.4 s: example.test")   # the gated page's host
        self.assertEqual((session.exit_unknown, session.pages, session.deadlines), (0, 0, 1))
        self.assertIsNone(session.page)
        read = session.get(URL)   # the next launch reads the trace and loads the page
        self.assertEqual((read.status_code, session.exit_country), (200, "US"))


# --- the ladder ---


@pytest.fixture
def env():
    return Env()


def deadline_on_home(env):
    """A factory whose home-rung session raises `PageDeadline` from `get()`."""
    original = env.session

    def factory(proxy_url, countries):
        session = original(proxy_url, countries)
        if proxy_url is None:
            def get(url):
                raise sb.PageDeadline("page over 1054 s: example.org")
            session.get = get
        return session
    return factory


def test_a_page_deadline_is_an_error_try_and_the_walk_goes_on_to_the_proxy_rung(env):
    env.ladder = env.make(session_factory=deadline_on_home(env))
    read = env.fetch("https://example.org/a/", PASS)
    assert read.passed and read.rung == "proxy"
    assert [(t["rung"], t["outcome"]) for t in read.tries] == [("home", "error"), ("proxy", "passed")]
    assert read.tries[0]["detail"].startswith("PageDeadline")
    assert [(t[0], t[1]) for t in env.tries()][:1] == [("home", "error")]


def test_a_hung_document_read_is_the_same_error_try(env):
    release = threading.Event()

    def launch(options):
        page = FakePage([])

        def title():
            release.wait(15)
            raise RuntimeError(CLOSED)
        page.title, page.url = title, "https://example.org/"
        return (lambda: None), page, HangDriver(release)

    def factory(proxy_url, countries):
        if proxy_url is not None:
            return env.session(proxy_url, countries)
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        session = sb.BrowserSession("t", lock=lock, engine="seleniumbase", launcher=launch)
        session.get = lambda url: SimpleNamespace(challenged=False, site_status=200)
        return session
    env.ladder = env.make(session_factory=factory)
    env.play(PASS)
    with unittest.mock.patch.object(ladder_mod, "READ_LIMIT_S", 0.3):
        read = env.fetch("https://example.org/a/")
    assert read.passed and read.rung == "proxy"
    first = read.tries[0]
    assert (first["rung"], first["outcome"]) == ("home", "error") and first["detail"].startswith("PageDeadline")
    assert "read over 0.3 s" in first["detail"]


def test_a_deadline_in_the_extract_after_a_pass_is_an_error_try_not_a_pass(env):
    """The page passed, then `extract` hung: the read must not pass without what `extract` reads (spec S7)."""
    release = threading.Event()

    def factory(proxy_url, countries):
        if proxy_url is not None:
            return env.session(proxy_url, countries)
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        session = sb.BrowserSession("t", lock=lock, engine="seleniumbase",
                                    launcher=lambda options: ((lambda: None), FakePage([]), HangDriver(release)))
        session.get = lambda url: SimpleNamespace(challenged=False, site_status=200)
        return session

    def extract(session):
        if getattr(session, "engine", None) != "seleniumbase":   # the proxy rung's fake session
            return ["link"]
        release.wait(15)
        raise RuntimeError(CLOSED)
    env.ladder = env.make(session_factory=factory, document=lambda session: ("A page", PASS[3], "<html></html>"))
    env.play(PASS)
    with unittest.mock.patch.object(ladder_mod, "READ_LIMIT_S", 0.3):
        read = env.fetch("https://example.org/a/", extract=extract)
    first = read.tries[0]
    assert (first["rung"], first["outcome"]) == ("home", "error") and first["detail"].startswith("PageDeadline")
    assert read.passed and read.rung == "proxy" and read.extracted == ["link"]


def test_a_session_without_deadline_runs_its_reads_unwrapped(env):
    assert not hasattr(FakeSession, "deadline")
    read = env.fetch("https://example.org/a/", PASS)
    assert read.passed and read.rung == "home"
    assert ladder_mod.READ_LIMIT_S == 60


def test_the_proxy_rung_retries_after_a_deadline(env):
    """`restart()` after a deadline works: the session was shut by the deadline, and a try's error does not end the rung."""
    calls = []
    original = env.session

    def factory(proxy_url, countries):
        session = original(proxy_url, countries)
        if proxy_url is not None:
            real_get = session.get

            def get(url):
                calls.append(1)
                if len(calls) == 1:
                    raise sb.PageDeadline("page over 667 s: example.org")
                return real_get(url)
            session.get = get
        return session
    env.ladder = env.make(session_factory=factory, policy=ladder_mod.Policy(proxy_tries=2))
    read = env.fetch("https://example.org/a/", CHALLENGE, PASS)
    assert read.passed and [t["outcome"] for t in read.tries] == ["blocked", "error", "passed"]


def test_the_log_is_quiet_when_nothing_expires(env, caplog):
    with caplog.at_level(logging.WARNING, logger="browser_lease"):
        env.fetch("https://example.org/a/", PASS)
    assert not [r for r in caplog.records if "deadline" in r.getMessage()]


# --- the driver's abort ---


class AbortTests(unittest.TestCase):
    def test_abort_cancels_the_tasks_pending_now_and_kills_chrome_but_leaves_later_tasks_alone(self):
        import asyncio
        import subprocess
        from types import SimpleNamespace
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        stuck = loop.create_task(asyncio.sleep(100))
        chrome = subprocess.Popen(["sleep", "30"])
        self.addCleanup(chrome.wait)
        self.addCleanup(chrome.kill)
        sel = SimpleNamespace(loop=loop, driver=SimpleNamespace(_process_pid=chrome.pid))
        sb._SeleniumDriver(sel, None, None).abort()
        self.assertEqual(chrome.wait(5), -9)   # SIGKILL, at once
        async def later():
            await asyncio.sleep(0)
            return "ran"
        # the loop was idle: the cancel runs at its next use, and spares what is started after the abort
        self.assertEqual(loop.run_until_complete(later()), "ran")
        loop.run_until_complete(asyncio.sleep(0))
        self.assertTrue(stuck.cancelled())

    def test_abort_spares_a_chrome_started_after_the_fire(self):
        # R-Q2: a late kill (the fire's work outlasted WATCHDOG_JOIN_S, get() relaunched on the same profile) must not
        # hit the new Chrome; both carry the profile's --user-data-dir
        profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, profile, True)

        def chrome():
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={profile}"])
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            return proc
        old = chrome()
        time.sleep(0.2)
        fired_at = sb._boot_ticks()
        # the clock is /proc's: the old process started at most ~0.2 s (plus start-up) before now
        old_start = sb._chrome_tree(profile)[old.pid]
        self.assertLessEqual(old_start, fired_at)
        self.assertLess(fired_at - old_start, 5 * os.sysconf("SC_CLK_TCK"))
        time.sleep(0.2)
        new = chrome()
        deadline = time.monotonic() + 3
        while new.pid not in sb._chrome_tree(profile) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreater(sb._chrome_tree(profile)[new.pid], fired_at)
        sel = SimpleNamespace(loop=None, driver=SimpleNamespace(_process_pid=0))
        sb._SeleniumDriver(sel, None, profile).abort(fired_at)
        self.assertEqual(old.wait(5), -9)
        self.assertIsNone(new.poll())
        # without fired_at (a direct call), both go
        sb._SeleniumDriver(sel, None, profile).abort()
        self.assertEqual(new.wait(5), -9)

    def test_abort_never_raises(self):
        from types import SimpleNamespace
        sb._SeleniumDriver(SimpleNamespace(), None, None).abort()   # no loop, no driver: both steps fail quietly
