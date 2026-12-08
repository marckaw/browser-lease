"""Host lock, priority preemption and page loading for the browser session. No browser is started: a fake launcher
stands in. Clients are named by rank: "high" is rank 2, "mid" rank 1, "low" rank 0."""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from browser_lease import session as sb

FAST = 0.01
RANKS = {"high": 2, "mid": 1, "low": 0}


class FakeReply:
    def __init__(self, status):
        self.status = status


class FakeResponse:
    """A response event: the main frame's document unless `frame` says otherwise."""

    def __init__(self, status, frame, navigation=True):
        self.status, self.frame = status, frame
        self.request = SimpleNamespace(is_navigation_request=lambda: navigation)


class FakePage:
    """A page whose challenged loads answer 403 and whose load after a cleared challenge answers 200 (Cloudflare
    reloads the page once its challenge solves). `navigating`: how many reads fail as a navigation in progress."""

    def __init__(self, log, statuses=None, challenge=None, navigating=0, exit=None, blank=None, blank_status=None,
                 plain=None, challenge_page=None, blank_title=None):
        self.challenge_page = challenge_page or ("Ci siamo quasi...", "<script>window._cf_chl_opt={}</script>", "")
        self.log, self.statuses, self.challenge, self.navigating = log, statuses or {}, challenge or {}, navigating
        self.blank = blank or {}   # url -> waits (timeouts) before its page appears; until then an empty document
        self.blank_status = blank_status or {}   # url -> the blank document's own status (default: the page's)
        self.plain = plain or {}   # url -> text of a titleless text page (`text/plain`, an IP echo)
        self.blank_title = blank_title or {}   # url -> the blank document's title (a head that streamed, no body yet)
        self.exit = exit   # host -> its trace text, or (status, text); a host not listed fails to load
        self.body = ""
        self.url, self._html, self._title, self._text, self.handlers = "about:blank", "", "", "", {}
        self.main_frame = object()
        self.was_challenged = False

    def goto(self, url, **_):
        self.log.append(("goto", url))
        self.url = url
        if url.endswith(sb.EXIT_TRACE_PATH):
            answer = (self.exit or {}).get(url.split("/")[2])
            if answer is None:
                raise RuntimeError("net::ERR_PROXY_CONNECTION_FAILED")
            status, self.body = answer if isinstance(answer, tuple) else (200, answer)
            if "requestfinished" in self.handlers:   # the lookup is a request like any other: its bytes count
                self.handlers["requestfinished"](SimpleNamespace(
                    sizes=lambda: {"responseBodySize": 250, "responseHeadersSize": 50}))
            return FakeReply(status)
        self.was_challenged = False
        self._render()
        status = 403 if self.was_challenged else (
            self.blank_status.get(url, self.statuses.get(url, 200)) if self.blank.get(url) else self.statuses.get(url, 200))
        self._emit(status)
        return FakeReply(status)

    def _emit(self, status, frame=None):
        if "response" in self.handlers:
            self.handlers["response"](FakeResponse(status, frame or self.main_frame))

    def reload(self, **_):
        self.log.append(("reload", self.url))
        self._render()

    def _render(self):
        if self.blank.get(self.url):
            self._title = self.blank_title.get(self.url, "")
            self._html = "<html><head><script>var x = 1;</script></head><body>\n </body></html>"
            self._text = "\n "
            return
        if self.url in self.plain:
            self._title, self._text = "", self.plain[self.url]
            self._html = f"<html><head></head><body><pre>{self._text}</pre></body></html>"
            return
        left = self.challenge.get(self.url, 0)
        if left:
            self.challenge[self.url] = left - 1
            self._title, self._html, self._text = self.challenge_page
            self.was_challenged = True
        else:
            if self.was_challenged and self._title != "Page":
                self._emit(self.statuses.get(self.url, 200))   # the reload after the challenge cleared
                self._emit(403, frame=object())                # an iframe's refusal is not the page's
            self._title, self._html, self._text = "Page", f"<p>{self.url}</p>", self.url

    def _read(self, value):
        if self.navigating:
            self.navigating -= 1
            raise RuntimeError("Page.content: Unable to retrieve content because the page is navigating")
        return value

    def inner_text(self, _selector):
        return self._read(self.body)

    def title(self):
        return self._read(self._title)

    def content(self):
        return self._read(self._html)

    def evaluate(self, script):
        assert script == sb.BODY_TEXT_JS, script
        return self._read(self._text)

    def route(self, pattern, handler):
        self.routes = getattr(self, "routes", []) + [(pattern, handler)]
        self.log.append(("route", pattern))

    def unroute(self, pattern, handler):
        self.routes = [r for r in self.routes if r != (pattern, handler)]
        self.log.append(("unroute", pattern))

    def wait_for_load_state(self, *_args, **_kw):
        self.log.append(("load_state", self.url))

    def wait_for_timeout(self, _ms):
        if self.blank.get(self.url):
            self.blank[self.url] -= 1
            self.log.append(("wait", self.url))
            if not self.blank[self.url] and not self.challenge.get(self.url):
                self._emit(self.statuses.get(self.url, 200))   # the page's own document arrives
            return self._render()
        self._render() if self.challenge.get(self.url) is not None else None

    def on(self, event, handler):
        self.handlers[event] = handler


def trace(ip, country):
    return f"fl=1\nip={ip}\nloc={country}\ntls=TLSv1.3\n"


def fake_launcher(log, exits=None, **page_args):
    """`exits`: one {host: trace} map per launch, in order (the last repeats); see FakePage.exit."""
    exits, launches = list(exits or [None]), []

    def launch(options):
        log.append(("launch", options.get("proxy", {}).get("server")))
        launches.append(1)
        page = FakePage(log, exit=exits[min(len(launches), len(exits)) - 1], **page_args)
        return (lambda: log.append(("close", None))), page
    return launch


class LockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def lock(self, app):
        lock = sb.HostLock(app, priority=RANKS.get(app, 0), directory=self.dir, poll_s=FAST)
        self.addCleanup(lock.close)
        return lock

    def test_one_holder_at_a_time(self):
        mid, low = self.lock("mid"), self.lock("low")
        mid.acquire(0)
        with self.assertRaises(sb.BrowserBusy) as raised:
            low.acquire(0.1)
        self.assertIn("mid", str(raised.exception))
        self.assertEqual(sb.read_holder(self.dir)["client"], "mid")
        mid.release()
        self.assertIsNone(sb.read_holder(self.dir))
        low.acquire(0)
        self.assertTrue(low.held)

    def test_priority_flag_seen_by_holder_only_while_a_higher_rank_asks(self):
        mid, high = self.lock("mid"), self.lock("high")
        mid.acquire(0)
        self.assertFalse(mid.priority_waiting())
        waiter = threading.Thread(target=high.acquire, args=(5,))
        waiter.start()
        deadline = time.monotonic() + 2
        while not mid.priority_waiting() and time.monotonic() < deadline:
            time.sleep(FAST)
        self.assertTrue(mid.priority_waiting())
        self.assertFalse(high.held)   # high waits for mid to let go
        mid.release()
        waiter.join(2)
        self.assertTrue(high.held)
        self.assertFalse(high.priority_waiting())   # high yields to no one
        high.release()
        self.assertFalse(mid.priority_waiting())

    def test_waiting_high_goes_before_a_waiting_low(self):
        mid, low, high = self.lock("mid"), self.lock("low"), self.lock("high")
        mid.acquire(0)
        got = []
        low_thread = threading.Thread(target=lambda: (low.acquire(5), got.append("low")))
        low_thread.start()
        high_thread = threading.Thread(target=lambda: (high.acquire(5), got.append("high")))
        high_thread.start()
        while not mid.priority_waiting():
            time.sleep(FAST)
        time.sleep(0.05)
        mid.release()
        high_thread.join(2)
        self.assertEqual(got, ["high"])
        time.sleep(0.05)
        self.assertEqual(got, ["high"])   # low still waits while high holds
        high.release()
        low_thread.join(2)
        self.assertEqual(got, ["high", "low"])

    def _spawn(self, priority):
        code = ("import sys; from browser_lease import session as sb; "
                "lock = sb.HostLock('child', priority=int(sys.argv[2]), directory=sys.argv[1], poll_s=0.01); "
                "lock.acquire(5); print('held', flush=True); import time; time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", code, str(self.dir), str(priority)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait(5)))
        self.assertEqual(child.stdout.readline().strip(), "held")
        return child

    def test_ranks(self):
        self.assertEqual([self.lock(app).priority for app in ("high", "mid", "low", "other")], [2, 1, 0, 0])
        self.assertEqual(sb.HostLock("top", priority=sb.MAX_RANK, directory=self.dir).priority, sb.MAX_RANK)
        for bad in (-1, sb.MAX_RANK + 1):
            with self.assertRaises(ValueError):
                sb.HostLock("x", priority=bad, directory=self.dir)

    def test_low_yields_to_mid_but_mid_not_to_low(self):
        low, mid = self.lock("low"), self.lock("mid")
        low.acquire(0)
        waiter = threading.Thread(target=mid.acquire, args=(5,))
        waiter.start()
        while not low.priority_waiting():
            time.sleep(FAST)
        low.release()
        waiter.join(2)
        self.assertTrue(mid.held)
        self.assertFalse(mid.priority_waiting())   # a waiting low is no reason for mid to yield
        with self.assertRaises(sb.BrowserBusy):
            low.acquire(0.05)
        self.assertFalse(mid.priority_waiting())

    def test_mid_keeps_its_place_through_a_yield_to_high(self):
        mid, low, high = self.lock("mid"), self.lock("low"), self.lock("high")
        mid.acquire(0)
        got = []
        high_thread = threading.Thread(target=lambda: (high.acquire(5), got.append("high")))
        high_thread.start()
        while not mid.priority_waiting():
            time.sleep(FAST)
        mid.release(keep_flag=True)   # a yield
        high_thread.join(2)
        low_thread = threading.Thread(target=lambda: (low.acquire(5), got.append("low")))
        low_thread.start()
        mid_thread = threading.Thread(target=lambda: (mid.acquire(5), got.append("mid")))
        mid_thread.start()
        time.sleep(0.05)
        high.release()
        mid_thread.join(2)
        time.sleep(0.05)
        self.assertEqual(got, ["high", "mid"])   # low waits behind the resuming mid
        mid.release()
        low_thread.join(2)
        self.assertEqual(got, ["high", "mid", "low"])

    def test_killed_holder_leaves_no_stale_lock(self):
        child = self._spawn(priority=0)
        low = self.lock("low")
        with self.assertRaises(sb.BrowserBusy):
            low.acquire(0.1)
        self.assertEqual(sb.read_holder(self.dir)["client"], "child")
        os.kill(child.pid, signal.SIGKILL)
        child.wait(5)
        low.acquire(2)
        self.assertTrue(low.held)

    def test_killed_high_leaves_no_stale_flag(self):
        child = self._spawn(priority=2)
        mid = self.lock("mid")
        self.assertTrue(mid.priority_waiting())
        os.kill(child.pid, signal.SIGKILL)
        child.wait(5)
        self.assertFalse(mid.priority_waiting())
        mid.acquire(2)

    def test_priority_timeout_drops_its_flag(self):
        mid, high = self.lock("mid"), self.lock("high")
        mid.acquire(0)
        with self.assertRaises(sb.BrowserBusy):
            high.acquire(0.1)
        self.assertFalse(mid.priority_waiting())


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def session(self, app, log, **kwargs):
        page_keys = ("statuses", "challenge", "navigating", "exits", "blank", "blank_status", "plain", "blank_title")
        page_args = {k: kwargs.pop(k) for k in page_keys if k in kwargs}
        lock = sb.HostLock(app, priority=RANKS.get(app, 0), directory=self.dir, poll_s=FAST)
        session = sb.BrowserSession(app, lock=lock, launcher=fake_launcher(log, **page_args), **kwargs)
        self.addCleanup(session.close)
        return session

    def test_holder_yields_to_a_higher_rank_and_resumes_at_the_next_page(self):
        log = []
        mid = self.session("mid", log)
        mid.get("https://site-a/1")
        high_log = []
        high = self.session("high", high_log)

        def high_run():
            high.open()
            log.append(("high holds", None))
            high.get("https://site-b/1")
            high.close()
            log.append(("high released", None))
        thread = threading.Thread(target=high_run)
        thread.start()
        while not mid.lock.priority_waiting():
            time.sleep(FAST)
        mid.get("https://site-a/2")   # yields before this page, waits, reopens, loads it
        thread.join(2)
        mid.get("https://site-a/3")
        low = [entry[0] if entry[0] != "goto" else entry[1] for entry in log]
        self.assertEqual(low, ["launch", "https://site-a/1", "close", "high holds", "high released", "launch",
                                  "https://site-a/2", "https://site-a/3"])
        self.assertEqual((mid.yields, mid.launches, mid.pages), (1, 2, 3))
        self.assertEqual(high_log, [("launch", None), ("goto", "https://site-b/1"), ("close", None)])

    def test_low_session_yields_to_a_mid_session(self):
        log = []
        low = self.session("low", log)
        low.get("https://site-c/1")
        mid = self.session("mid", [])
        thread = threading.Thread(target=lambda: (mid.open(), log.append(("mid holds", None)), mid.close()))
        thread.start()
        while not low.lock.priority_waiting():
            time.sleep(FAST)
        low.get("https://site-c/2")
        thread.join(2)
        steps = [entry[0] if entry[0] != "goto" else entry[1] for entry in log]
        self.assertEqual(steps, ["launch", "https://site-c/1", "close", "mid holds", "launch", "https://site-c/2"])
        self.assertEqual(low.yields, 1)

    def test_no_yield_without_a_higher_rank(self):
        log = []
        mid = self.session("mid", log)
        mid.get("https://site-a/0")
        for n in (1, 2):
            self.assertFalse(mid.checkpoint())
            mid.get(f"https://site-a/{n}")
        self.assertEqual((mid.yields, mid.launches), (0, 1))

    def test_launch_failure_releases_the_lock(self):
        def broken(_options):
            raise RuntimeError("no browser")
        lock = sb.HostLock("mid", priority=1, directory=self.dir, poll_s=FAST)
        session = sb.BrowserSession("mid", lock=lock, launcher=broken)
        with self.assertRaises(RuntimeError):
            session.open()
        self.assertIsNone(sb.read_holder(self.dir))
        session.close()

    def test_low_memory_refuses_after_taking_the_lock_and_releases_it(self):
        meminfo = self.dir / "meminfo"
        meminfo.write_text("MemTotal: 6000000 kB\nMemAvailable: 1048576 kB\n")
        session = self.session("mid", [], min_mem_mb=1500, meminfo=str(meminfo))
        with self.assertRaises(sb.LowMemory):
            session.open()
        self.assertIsNone(sb.read_holder(self.dir))

    def test_unreadable_memory_refuses_when_a_minimum_is_set(self):
        session = self.session("mid", [], min_mem_mb=1500, meminfo=str(self.dir / "no-such-meminfo"))
        with self.assertRaisesRegex(sb.LowMemory, "unreadable"):
            session.open()
        self.assertIsNone(sb.read_holder(self.dir))
        launched = self.session("mid", [], meminfo=str(self.dir / "no-such-meminfo"))  # no minimum: no check
        launched.open()
        launched.close()

    def test_challenge_by_marker_waits_reloads_and_reports_403(self):
        log = []
        session = self.session("high", log, challenge={"https://a/": 100}, challenge_wait_s=2, challenge_retries=1)
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.challenged, session.challenged), (403, True, 1))
        self.assertIn(("reload", "https://a/"), log)

    def test_challenge_that_clears_returns_the_page(self):
        session = self.session("high", [], challenge={"https://a/?q=x+y": 2}, challenge_wait_s=5)
        reply = session.get("https://a/", params={"q": "x y"})
        self.assertEqual((reply.status_code, reply.challenged), (200, False))
        self.assertEqual(reply.url, "https://a/?q=x+y")
        # The page's own status, not the 403 the challenge was served with, nor an iframe's.
        self.assertEqual(reply.site_status, 200)

    def test_a_still_challenged_page_keeps_the_challenge_status(self):
        session = self.session("high", [], challenge={"https://a/": 100}, challenge_wait_s=1, challenge_retries=0)
        self.assertEqual(session.get("https://a/").site_status, 403)

    def test_a_read_while_the_page_reloads_is_tried_again(self):
        log = []
        session = self.session("high", log, challenge={"https://a/": 1}, challenge_wait_s=5, navigating=2)
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.challenged, reply.site_status), (200, False, 200))
        self.assertEqual(log.count(("load_state", "https://a/")), 2)

    def test_a_page_that_keeps_navigating_is_an_error(self):
        session = self.session("high", [], navigating=sb.NAVIGATING_RETRIES + 1)
        with self.assertRaises(RuntimeError):
            session.get("https://a/")
        self.assertEqual(session.errors, 1)

    def test_gone_status_passes_through(self):
        session = self.session("mid", [], statuses={"https://a/": 410, "https://b/": 500})
        self.assertEqual(session.get("https://a/").status_code, 410)
        reply = session.get("https://b/")
        self.assertEqual((reply.status_code, reply.site_status), (200, 500))

    def test_blank_document_that_loads_on_a_re_read_is_the_page(self):
        log = []
        session = self.session("mid", log, blank={"https://a/": 2})
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.text), (200, False, "<p>https://a/</p>"))
        self.assertEqual([e for e in log if e[0] == "wait"], [("wait", "https://a/")] * 2)
        self.assertEqual(session.counts()["blank"], 0)

    def test_blank_document_that_stays_blank_is_not_a_pass(self):
        log = []
        session = self.session("mid", log, blank={"https://a/": 99})
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.challenged), (sb.BLANK_STATUS, True, False))
        self.assertEqual(reply.site_status, 200)
        self.assertEqual(len([e for e in log if e[0] == "wait"]), sb.BLANK_RETRIES)   # waited, then gave up
        self.assertEqual(session.counts()["blank"], 1)
        self.assertEqual(session.get("https://b/").status_code, 200)   # the next page is read afresh

    def test_titled_blank_document_is_still_blank(self):
        log = []
        session = self.session("mid", log, blank={"https://a/": 99}, blank_title={"https://a/": "Listing | Site"})
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.challenged), (sb.BLANK_STATUS, True, False))
        self.assertEqual(len([e for e in log if e[0] == "wait"]), sb.BLANK_RETRIES)

    def test_titled_blank_document_that_loads_on_a_re_read_is_the_page(self):
        reply = self.session("mid", [], blank={"https://a/": 1}, blank_title={"https://a/": "Listing"}).get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.text), (200, False, "<p>https://a/</p>"))

    def test_blank_check_off(self):
        log = []
        reply = self.session("mid", log, blank={"https://a/": 99}, blank_check=False).get("https://a/")
        self.assertEqual((reply.status_code, reply.blank), (200, False))
        self.assertEqual([e for e in log if e[0] == "wait"], [])

    def test_titleless_text_page_is_not_blank(self):
        log = []
        reply = self.session("mid", log, plain={"https://a/": '{"ip": "192.0.2.1"}'}).get("https://a/")
        self.assertEqual((reply.status_code, reply.blank), (200, False))
        self.assertIn("192.0.2.1", reply.text)
        self.assertEqual([e for e in log if e[0] in ("wait", "load_state")], [])

    def test_blank_gone_page_stays_gone(self):
        reply = self.session("mid", [], statuses={"https://a/": 404}, blank={"https://a/": 99}).get("https://a/")
        self.assertEqual((reply.status_code, reply.blank), (404, False))

    def test_blank_document_that_turns_into_a_challenge_is_waited_out(self):
        log = []
        session = self.session("mid", log, blank={"https://a/": 1}, challenge={"https://a/": 2})
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.challenged, reply.text), (200, False, False,
                                                                                        "<p>https://a/</p>"))

    def test_blank_document_that_turns_into_a_challenge_that_stays_is_403(self):
        log = []
        session = self.session("mid", log, blank={"https://a/": 1}, challenge={"https://a/": 99}, challenge_wait_s=2)
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.blank, reply.challenged), (403, False, True))
        self.assertEqual(session.counts()["challenged"], 1)

    def test_blank_document_re_read_takes_the_later_document_status(self):
        session = self.session("mid", [], statuses={"https://a/": 404}, blank={"https://a/": 1},
                               blank_status={"https://a/": 200})
        reply = session.get("https://a/")
        self.assertEqual((reply.status_code, reply.site_status, reply.blank, reply.challenged), (404, 404, False, False))

    def test_blank_retries_zero_reports_at_once(self):
        log = []
        reply = self.session("mid", log, blank={"https://a/": 99}, blank_retries=0).get("https://a/")
        self.assertEqual((reply.status_code, reply.blank), (sb.BLANK_STATUS, True))
        self.assertEqual([e for e in log if e[0] == "wait"], [])

    def test_restart_keeps_the_lock_and_relaunches(self):
        log = []
        session = self.session("high", log, proxy_url=f"http://{'user:secretpw'}@gw.example:823")
        session.open()
        session.restart()
        self.assertEqual([e for e in log if e[0] != "goto"],
                         [("launch", "http://gw.example:823"), ("close", None), ("launch", "http://gw.example:823")])
        self.assertTrue(session.lock.held)
        self.assertEqual(session.mask(f"failed via http://{'user:secretpw'}@gw.example:823 secretpw"),
                         "failed via http://***@gw.example:823 ***")

    def test_options(self):
        session = sb.BrowserSession("mid", priority=1, user_data_dir=self.dir / "profile", proxy_url="http://u:p@h:1",
                                    launch_options={"humanize": False}, lock=sb.HostLock("mid", priority=1, directory=self.dir))
        self.addCleanup(session.close)
        options = session.options()
        self.assertEqual(options["proxy"], {"server": "http://h:1", "username": "u", "password": "p"})
        self.assertEqual((options["geoip"], options["persistent_context"], options["humanize"], options["os"]),
                         (True, True, False, "windows"))

    def test_byte_count_from_request_sizes(self):
        session = self.session("high", [], count_bytes=True)
        session.open()
        handler = session.page.handlers["requestfinished"]

        class Request:
            def __init__(self, sizes):
                self._sizes = sizes

            def sizes(self):
                if self._sizes is None:
                    raise RuntimeError("gone")
                return self._sizes
        handler(Request({"responseBodySize": 1000, "responseHeadersSize": 200}))
        handler(Request(None))
        self.assertEqual(session.bytes, 1200)


class ExitCheckTests(unittest.TestCase):
    """Before a host's first page in a launch, its own trace gives the exit country; one outside
    `exit_countries` relaunches."""
    PROXY = f"http://{'user:secretpw'}@gw.example:823"
    A, B = "https://a.example/page", "https://b.example/page"
    setUp, session = SessionTests.setUp, SessionTests.session

    def proxied(self, log, exits, **kwargs):
        kwargs.setdefault("proxy_url", self.PROXY)
        kwargs.setdefault("exit_countries", ("US",))
        return self.session("high", log, exits=exits, **kwargs)

    def launches(self, log):
        return [e for e in log if e[0] == "launch"]

    def traces(self, log):
        return [e[1] for e in log if e[0] == "goto" and e[1].endswith(sb.EXIT_TRACE_PATH)]

    def test_an_allowed_exit_is_read_from_the_page_host_before_the_page(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.2.3.4", "US")}])
        reply = session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_country, session.launches), ("1.2.3.4", "US", 1))
        self.assertEqual([e for e in log if e[0] == "goto"],
                         [("goto", "https://a.example/cdn-cgi/trace"), ("goto", self.A)])
        self.assertEqual((reply.status_code, session.counts()["exit_checks"], session.counts()["exit_rejected"]),
                         (200, 1, 0))

    def test_only_the_trace_document_is_allowed_through_and_the_route_is_removed(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.2.3.4", "US")}])
        session.get(self.A)
        self.assertEqual([e[0] for e in log if e[0] in ("route", "unroute", "goto")][:3], ["route", "goto", "unroute"])
        self.assertEqual(session.page.routes, [])
        calls = []

        def route(resource_type):
            return SimpleNamespace(request=SimpleNamespace(resource_type=resource_type),
                                   continue_=lambda: calls.append("continue"), abort=lambda: calls.append("abort"))
        for kind in ("document", "image", "stylesheet", "script"):
            sb._documents_only(route(kind))
        self.assertEqual(calls, ["continue", "abort", "abort", "abort"])

    def test_the_route_is_removed_when_the_trace_fails_to_load(self):
        log = []
        session = self.proxied(log, [{}])
        session.get(self.A)
        self.assertEqual(session.page.routes, [])
        self.assertIn(("unroute", "**/*"), log)

    def test_no_launch_time_read(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.2.3.4", "US")}])
        session.open()
        self.assertEqual((self.traces(log), session.exit_ip, session.exit_checks), ([], None, 0))

    def test_each_host_is_read_once_per_launch_and_has_its_own_exit(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.1.1.1", "US"), "b.example": trace("2.2.2.2", "US")}])
        session.get(self.A)
        session.get(self.B)
        self.assertEqual((session.exit_ip, session.exit_checks), ("2.2.2.2", 2))
        session.get("https://a.example/other")   # cached: no read, and the reading is a's again
        self.assertEqual((session.exit_ip, session.exit_checks), ("1.1.1.1", 2))
        self.assertEqual(self.traces(log), ["https://a.example/cdn-cgi/trace", "https://b.example/cdn-cgi/trace"])

    def test_a_rejected_exit_relaunches_until_an_allowed_one(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("5.5.5.5", "IT")}, {"a.example": trace("6.6.6.6", "ES")},
                                     {"a.example": trace("7.7.7.7", "US")}])
        reply = session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_country, session.launches), ("7.7.7.7", "US", 3))
        self.assertEqual([e[0] for e in log if e[0] in ("launch", "close")],
                         ["launch", "close", "launch", "close", "launch"])
        self.assertEqual((session.exit_checks, session.exit_rejected, reply.status_code), (3, 2, 200))
        self.assertTrue(session.lock.held)
        self.assertEqual(log.count(("goto", self.A)), 1)   # the page itself loads once, in the allowed browser

    def test_n_rejections_raise_with_no_page_loaded_and_the_lock_kept_for_the_caller_to_close(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("5.5.5.5", "IT")}], exit_tries=3)
        with self.assertRaises(sb.ExitNotAllowed):
            session.get(self.A)
        self.assertEqual((len(self.launches(log)), len([e for e in log if e[0] == "close"])), (3, 3))
        self.assertNotIn(("goto", self.A), log)
        self.assertEqual((session.pages, session.counts()["exit_rejected"]), (0, 3))
        self.assertIsNone(session.page)
        self.assertTrue(session.lock.held)
        session.close()
        self.assertIsNone(sb.read_holder(self.dir))

    def test_a_get_after_an_exhausted_gate_launches_again(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("5.5.5.5", "IT")}] * 2 + [{"a.example": trace("1.1.1.1", "US")}],
                               exit_tries=2)
        with self.assertRaises(sb.ExitNotAllowed):
            session.get(self.A)
        self.assertEqual(session.get(self.A).status_code, 200)
        self.assertEqual((session.exit_country, session.launches), ("US", 3))

    def test_a_host_rejected_after_another_passed_relaunches_and_forgets_both(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.1.1.1", "US"), "b.example": trace("5.5.5.5", "IT")},
                                     {"a.example": trace("3.3.3.3", "US"), "b.example": trace("4.4.4.4", "US")}])
        session.get(self.A)
        session.get(self.B)
        self.assertEqual((session.exit_ip, session.launches), ("4.4.4.4", 2))
        session.get(self.A)   # a's exit changed with the relaunch: read again
        self.assertEqual((session.exit_ip, session.exit_checks), ("3.3.3.3", 4))

    def test_an_unreadable_country_proceeds_is_counted_unknown_and_is_not_read_again(self):
        log = []
        session = self.proxied(log, [{}])   # the trace fails to load
        self.assertEqual(session.get(self.A).status_code, 200)
        session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_country, session.launches), (None, None, 1))
        self.assertEqual((session.exit_checks, session.exit_unknown, session.exit_rejected), (1, 1, 0))
        self.assertEqual(len(self.traces(log)), 1)

    def test_a_host_without_a_trace_is_unknown(self):
        session = self.proxied([], [{"a.example": (404, "<html>Not found ip=1.2.3.4 loc=IT</html>")}])
        self.assertEqual(session.get(self.A).status_code, 200)
        self.assertEqual((session.exit_ip, session.exit_country, session.exit_unknown), (None, None, 1))

    def test_an_ip_without_loc_is_looked_up_in_the_geoip_database(self):
        looked_up = []

        def country(ip):
            looked_up.append(ip)
            return "IT" if ip == "8.8.4.4" else "US"
        original, sb.country_of = sb.country_of, country
        self.addCleanup(setattr, sb, "country_of", original)
        session = self.proxied([], [{"a.example": "ip=8.8.4.4\n"}, {"a.example": "ip=9.9.9.9\n"}])
        session.get(self.A)
        self.assertEqual(looked_up, ["8.8.4.4", "9.9.9.9"])
        self.assertEqual((session.exit_ip, session.exit_country, session.launches), ("9.9.9.9", "US", 2))

    def test_an_ip_without_loc_and_no_database_answer_is_unknown(self):
        original, sb.country_of = sb.country_of, lambda ip: None
        self.addCleanup(setattr, sb, "country_of", original)
        session = self.proxied([], [{"a.example": "ip=8.8.4.4\n"}])
        session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_country, session.exit_unknown), ("8.8.4.4", None, 1))

    def test_no_check_without_exit_countries_or_without_a_proxy(self):
        for kwargs in ({"exit_countries": None}, {"proxy_url": None}):
            log = []
            session = self.proxied(log, [{"a.example": trace("5.5.5.5", "IT")}], **kwargs)
            session.get(self.A)
            self.assertEqual(self.traces(log), [])
            self.assertEqual((session.exit_checks, session.launches), (0, 1))
            session.close()

    def test_a_url_without_a_web_host_is_not_checked(self):
        log = []
        session = self.proxied(log, [{}])
        session.get("about:blank")
        self.assertEqual((self.traces(log), session.exit_checks), ([], 0))

    def test_restart_forgets_the_readings(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.1.1.1", "US")}, {"a.example": trace("2.2.2.2", "US")}])
        session.get(self.A)
        session.restart()
        self.assertEqual((session.exit_ip, session.exit_country), (None, None))
        session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_checks, session.launches), ("2.2.2.2", 2, 2))

    def test_a_resumed_checkpoint_reads_the_host_in_the_new_browser(self):
        log = []
        session = self.proxied(log, [{"a.example": trace("1.1.1.1", "US")}, {"a.example": trace("3.3.3.3", "US")}])
        session.get(self.A)
        waiting = iter([True, False])   # a higher rank asks once, so the next get yields and resumes
        session.lock.priority_waiting = lambda: next(waiting, False)
        session.get(self.A)
        self.assertEqual((session.exit_ip, session.exit_checks, session.launches, session.yields),
                         ("3.3.3.3", 2, 2, 1))

    def test_the_reads_bytes_count_and_a_rejected_launchs_are_kept(self):
        session = self.proxied([], [{"a.example": trace("5.5.5.5", "IT")}, {"a.example": trace("1.1.1.1", "US")}],
                               count_bytes=True)
        session.get(self.A)
        self.assertEqual(session.bytes, 600)

    def test_locale_is_pinned_when_proxied_and_can_be_overridden(self):
        log = []
        session = self.proxied(log, [{"trace": trace("1.1.1.1", "US")}])
        self.assertEqual(session.options()["locale"], "en-US")
        other = self.proxied(log, [{}], launch_options={"locale": "de-DE"})
        self.assertEqual(other.options()["locale"], "de-DE")
        direct = self.proxied(log, [{}], proxy_url=None)
        self.assertNotIn("locale", direct.options())

    def forget_with(self, public_ip):
        """Run `_forget_exit_ip` against a stand-in `camoufox.ip` module whose `public_ip` is `public_ip`."""
        import types
        module, package = types.ModuleType("camoufox.ip"), types.ModuleType("camoufox")
        module.public_ip, package.ip = public_ip, module
        with unittest.mock.patch.dict(sys.modules, {"camoufox": package, "camoufox.ip": module}):
            sb._forget_exit_ip()

    def test_the_exit_ip_cache_is_cleared_when_present(self):
        cleared = []
        self.forget_with(SimpleNamespace(cache_clear=lambda: cleared.append(1)))
        self.assertEqual(cleared, [1])

    def test_the_exit_ip_cache_clear_tolerates_a_missing_attribute(self):
        self.forget_with(lambda proxy=None: "x")   # a Camoufox without lru_cache on it


if __name__ == "__main__":
    unittest.main()
