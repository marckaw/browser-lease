"""The FlareSolverr-compatible solver server: real HTTP on an ephemeral port, a real `BrowserSession` with a fake
launcher (no browser). Synthetic hosts only."""
import json
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from browser_lease import __version__, solver
from browser_lease import session as sb
from test_session import FakePage

UA = "Mozilla/5.0 (fake)"
HOST = "https://site-a"


class SolverPage(FakePage):
    """A FakePage that also knows its context's cookies and the user agent; records the threads that touch it."""

    def __init__(self, *args, threads, added, **kwargs):
        super().__init__(*args, **kwargs)
        self.threads = threads
        self.context = SimpleNamespace(cookies=self._cookies, add_cookies=self._add)
        self.added = added

    def _cookies(self):
        self.threads.add(threading.get_ident())
        return [{"name": "clearance", "value": "abc", "domain": "site-a"}, *self.added]

    def _add(self, cookies):
        self.threads.add(threading.get_ident())
        self.added.extend(cookies)

    def goto(self, url, **kw):
        self.threads.add(threading.get_ident())
        return super().goto(url, **kw)

    def evaluate(self, script):
        self.threads.add(threading.get_ident())
        return UA if script == "navigator.userAgent" else super().evaluate(script)


class Harness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.log, self.threads, self.added, self.page_args = [], set(), [], {}

    def start(self, idle_s=60.0, allow=(), **page_args):
        self.page_args.update(page_args)

        def launch(_options):
            self.log.append(("launch", None))
            page = SolverPage(self.log, threads=self.threads, added=self.added, **self.page_args)
            return (lambda: self.log.append(("close", None))), page

        def factory():
            lock = sb.HostLock("solver", directory=self.dir, poll_s=0.01)
            return sb.BrowserSession("solver", lock=lock, launcher=launch, challenge_wait_s=2)
        self.solver = solver.Solver(factory, idle_s=idle_s)
        self.server = solver.SolverServer(("127.0.0.1", 0), self.solver, allow)
        self.solver.start()
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.solver.stop()

    def call(self, path="/v1", body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def get(self, url=HOST + "/p", **extra):
        return self.call(body={"cmd": "request.get", "url": url, **extra})


class EndpointTests(Harness):
    def test_root_and_health(self):
        self.start()
        self.assertEqual(self.call("/"), (200, {"msg": "FlareSolverr is ready!", "version": __version__, "userAgent": ""}))
        self.assertEqual(self.call("/health"), (200, {"status": "ok"}))
        self.assertEqual(self.call("/nope")[0], 404)

    def test_ok_returns_html_cookies_and_user_agent(self):
        self.start()
        code, body = self.get(HOST + "/p")
        self.assertEqual(code, 200)
        self.assertEqual((body["status"], body["message"], body["version"]), ("ok", "", __version__))
        solution = body["solution"]
        self.assertEqual((solution["status"], solution["userAgent"], solution["headers"]), (200, UA, {}))
        self.assertIn(HOST + "/p", solution["response"])
        self.assertEqual(solution["cookies"][0]["name"], "clearance")
        self.assertLessEqual(body["startTimestamp"], body["endTimestamp"])

    def test_return_only_cookies_blanks_the_response(self):
        self.start()
        _, body = self.get(returnOnlyCookies=True)
        self.assertEqual(body["solution"]["response"], "")
        self.assertTrue(body["solution"]["cookies"])

    def test_request_cookies_are_added_before_the_load(self):
        self.start()
        self.get(cookies=[{"name": "a", "value": "1", "domain": "site-a", "path": "/x"}, {"name": "b", "value": "2"}])
        self.assertEqual(self.added, [{"name": "a", "value": "1", "domain": "site-a", "path": "/x"},
                                      {"name": "b", "value": "2", "url": HOST + "/p"}])

    def test_challenged_is_a_500_error(self):
        self.start(challenge={HOST + "/p": 10 ** 6})
        code, body = self.get()
        self.assertEqual((code, body["status"], body["message"]), (500, "error", "challenge not solved"))
        self.assertNotIn("solution", body)

    def test_blank_is_a_500_error(self):
        self.start(blank={HOST + "/p": 10 ** 6})
        code, body = self.get()
        self.assertEqual((code, body["message"]), (500, "blank document"))

    def test_404_is_ok_with_status_404(self):
        self.start(statuses={HOST + "/p": 404})
        code, body = self.get()
        self.assertEqual((code, body["status"], body["solution"]["status"]), (200, "ok", 404))

    def test_busy_is_a_500_error(self):
        self.start()
        holder = sb.HostLock("other", directory=self.dir, poll_s=0.01)
        self.addCleanup(holder.close)
        holder.acquire()
        with (unittest.mock.patch.object(solver, "FLOOR_S", 0.1), unittest.mock.patch.object(solver, "RESERVE_S", 0)):
            code, body = self.get(maxTimeout=300)
        self.assertEqual((code, body["message"]), (500, "browser busy"))

    def test_other_exception_is_masked_and_shuts_the_browser(self):
        self.start()
        with unittest.mock.patch.object(SolverPage, "goto", side_effect=RuntimeError("boom http://u:pw@proxy:1/")):
            code, body = self.get()
        self.assertEqual(code, 500)
        self.assertIn("RuntimeError: boom", body["message"])
        self.assertIsNone(sb.read_holder(self.dir))   # the session closed: lock free
        self.assertEqual(self.get()[0], 200)          # the next job launches a new browser
        self.assertEqual([e[0] for e in self.log if e[0] in ("launch", "close")], ["launch", "close", "launch"])


class RefusalTests(Harness):
    def test_refusals_are_500_errors_with_a_message(self):
        self.start(allow=("site-a",))
        cases = [
            ({"cmd": "request.post", "url": HOST}, "not supported"),
            ({"cmd": "sessions.create"}, "not supported"),
            ({"cmd": "request.get", "url": HOST, "proxy": {"url": "http://x:1"}}, "per-request proxies are not supported"),
            ({"cmd": "request.get", "url": HOST, "proxy": "http://x:1"}, "per-request proxies are not supported"),
            ({"cmd": "request.get", "url": "https://[::1/x"}, "http or https"),
            ({"cmd": "request.post", "url": "https://[::1/x"}, "not supported"),
            ({"cmd": "request.get", "url": "ftp://site-a/x"}, "http or https"),
            ({"cmd": "request.get"}, "http or https"),
            ({"cmd": "request.get", "url": "https://elsewhere/x"}, "not allowed"),
            ({"cmd": "request.get", "url": "https://site-a.evil.example/x"}, "not allowed"),
            ({"cmd": "request.get", "url": HOST, "maxTimeout": "soon"}, "maxTimeout"),
            ({"cmd": "request.get", "url": HOST, "cookies": [{"name": "a"}]}, "cookies"),
        ]
        for body, text in cases:
            code, reply = self.call(body=body)
            self.assertEqual((code, reply["status"]), (500, "error"), body)
            self.assertIn(text, reply["message"], body)
        self.assertEqual(self.log, [])   # nothing launched

    def test_proxy_without_a_url_is_no_proxy(self):
        self.start(allow=("site-a",))
        for proxy in ({}, {"url": ""}, {"url": None}, {"username": "u"}, None, "", [], False):
            code, reply = self.get(HOST + "/p", proxy=proxy)
            self.assertEqual((code, reply["status"]), (200, "ok"), proxy)

    def test_the_solve_line_says_whether_the_browser_met_a_challenge(self):
        """Base #25: `outcome=ok` alone cannot tell a clean page from a cleared challenge."""
        self.start(challenge={HOST + "/cleared": 1, HOST + "/stuck": 10 ** 6})
        lines = {}
        for path in ("clean", "cleared", "stuck"):
            with self.assertLogs("browser_lease.solver", "INFO") as logged:
                self.get(HOST + "/" + path)
            lines[path] = next(m for m in logged.output if "solve host=" in m)
        self.assertRegex(lines["clean"], r"solve host=site-a outcome=ok met_challenge=0 [\d.]+s$")
        self.assertRegex(lines["cleared"], r"solve host=site-a outcome=ok met_challenge=1 [\d.]+s$")
        self.assertRegex(lines["stuck"], r"solve host=site-a outcome=challenged met_challenge=1 [\d.]+s$")

    def test_refusal_logs_host_and_reason_without_the_query(self):
        self.start(allow=("site-a",))
        with self.assertLogs("browser_lease.solver", "WARNING") as logged:
            self.get(HOST + "/p?token=secret", proxy={"url": "http://user:pw@x:1"})
            self.get("https://elsewhere/x?token=secret")
            self.call(body={"cmd": "sessions.create"})
            self.get("https://a\x1bb/x")
        self.assertEqual(logged.output, [
            "WARNING:browser_lease.solver:refused host=site-a reason=per-request proxies are not supported",
            "WARNING:browser_lease.solver:refused host=elsewhere reason=host elsewhere is not allowed",
            "WARNING:browser_lease.solver:refused host=- reason=cmd 'sessions.create' not supported (request.get only)",
            "WARNING:browser_lease.solver:refused host=a\\x1bb reason=host a\\x1bb is not allowed",
        ])

    def test_allowed_domain_and_subdomain_pass(self):
        self.start(allow=("site-a",))
        self.assertEqual(self.get("https://www.site-a/p")[0], 200)
        self.assertEqual(self.get("https://site-a/p")[0], 200)

    def test_bad_body_is_a_500_error(self):
        self.start()
        request = urllib.request.Request(self.base + "/v1", data=b"not json")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 500)

    def test_max_timeout_is_capped(self):
        jobs, submit = [], solver.Solver.submit
        self.start()
        with unittest.mock.patch.object(solver.Solver, "submit", lambda me, j: (jobs.append(j), submit(me, j))):
            self.get(maxTimeout=10 ** 9)
        self.assertAlmostEqual(jobs[0].deadline - jobs[0].started, solver.MAX_TIMEOUT_MS / 1000)


class WorkerTests(Harness):
    def test_job_past_its_deadline_fails_with_timeout_and_no_load(self):
        self.start()
        job = solver.Job(HOST + "/p", 1000)
        job.deadline = time.monotonic() - 1
        self.solver.submit(job)
        self.assertTrue(job.done.wait(5))
        self.assertEqual((job.reply[0], job.reply[1]["message"]), (500, "Timeout"))
        self.assertEqual(self.log, [])

    def test_idle_close_releases_the_host_lock(self):
        self.start(idle_s=0.1)
        self.assertEqual(self.get()[0], 200)
        deadline = time.monotonic() + 5
        while sb.read_holder(self.dir) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(sb.read_holder(self.dir))
        self.assertIn(("close", None), self.log)
        self.assertEqual(self.get()[0], 200)   # a new browser for the next job
        self.assertEqual(len([e for e in self.log if e == ("launch", None)]), 2)

    def test_browser_stays_open_between_jobs(self):
        self.start()
        self.get()
        self.get()
        self.assertEqual(len([e for e in self.log if e == ("launch", None)]), 1)
        self.assertEqual(sb.read_holder(self.dir)["client"], "solver")

    def test_every_page_call_runs_on_one_thread(self):
        self.start()
        threads = [threading.Thread(target=self.get, args=(HOST + f"/p{n}",)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(self.threads, {self.solver.thread.ident})

    def test_session_time_budget_is_time_left_minus_reserve(self):
        self.start()
        seen = []
        original = sb.BrowserSession.open

        def spy(session):
            seen.append(session.wait_timeout_s)
            return original(session)
        with unittest.mock.patch.object(sb.BrowserSession, "open", spy):
            self.get(maxTimeout=120_000)
            self.get(maxTimeout=10_000)
        self.assertAlmostEqual(seen[0], 90, delta=1)
        self.assertEqual(seen[1], solver.FLOOR_S)

    def test_stop_fails_queued_jobs_without_loading(self):
        self.start()
        self.solver.stopping = True
        job = solver.Job(HOST + "/p", 60_000)
        self.solver.submit(job)
        self.assertTrue(job.done.wait(5))
        self.assertEqual((job.reply[0], job.reply[1]["message"]), (500, "solver shutting down"))
        self.assertEqual(self.log, [])


class MainTests(unittest.TestCase):
    def test_priority_out_of_range_exits_at_startup(self):
        with (unittest.mock.patch.object(solver, "check_engine") as check, self.assertRaises(SystemExit),
              unittest.mock.patch("sys.stderr")):
            solver.main(["--priority", str(sb.MAX_RANK + 1)])
        check.assert_not_called()

    def test_defaults(self):
        args = solver.build_parser().parse_args([])
        self.assertEqual((args.host, args.port, args.engine, args.idle_s, args.challenge_wait_s, args.allow_domain),
                         ("127.0.0.1", 8191, "invisible", 60.0, 45, []))

    def test_missing_engine_exits_with_the_install_hint(self):
        blocked = {"invisible_playwright": None, "invisible_playwright.sync_api": None}
        with unittest.mock.patch.dict("sys.modules", blocked), self.assertRaises(SystemExit) as caught:
            solver.check_engine("invisible")
        self.assertIn("pip install browser-lease[invisible]", str(caught.exception))

    def test_seleniumbase_is_a_choice_and_gives_its_install_hint(self):
        args = solver.build_parser().parse_args(["--engine", "seleniumbase"])
        self.assertEqual(args.engine, "seleniumbase")
        with unittest.mock.patch.dict("sys.modules", {"seleniumbase": None}), self.assertRaises(SystemExit) as caught:
            solver.check_engine("seleniumbase")
        self.assertIn("pip install browser-lease[seleniumbase]", str(caught.exception))

    def test_host_allowed(self):
        self.assertTrue(solver.host_allowed("Www.Site-A.", ("site-a",)))
        self.assertTrue(solver.host_allowed("anything", ()))
        self.assertFalse(solver.host_allowed("notsite-a", ("site-a",)))
