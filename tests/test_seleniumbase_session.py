"""`BrowserSession(engine="seleniumbase")` with a fake three-tuple launcher: Playwright navigation, the driver's solver, the
relay's bytes, the load wait. No browser. Two-tuple launchers stay in test_session.py."""
import logging
import tempfile
import unittest
import unittest.mock

from browser_lease import session as sb
from test_session import FakePage

URL = "https://example.test/page"
PROXY = f"http://{'alice:s3cretpw'}@proxy.test:8000"
CLOUDFLARE = ("Just a moment...", "<script>window._cf_chl_opt={}</script>", "")
DDOS = ("DDoS-Guard", "<html></html>", "Checking your browser before accessing the site")
MANUAL = ("DDoS-Guard", "<html></html>", "We could not verify your browser automatically. Please click the button.")
FOREVER = 10_000


class SbPage(FakePage):
    """FakePage that counts the seconds a challenge wait takes and records load-state waits."""

    def wait_for_timeout(self, ms):
        self.log.append(("tick", ms))
        super().wait_for_timeout(ms)

    def wait_for_load_state(self, state="load", **kw):
        self.log.append(("load_state", state, kw.get("timeout")))
        if getattr(self, "load_error", None) and state == "load":
            raise self.load_error


class FakeDriver:
    """SeleniumBase's part: the solver and the relay's bytes. `clears_on`: the solve number (1-based) that clears the
    challenge."""

    def __init__(self, page, log, clears_on=None, solve_error=None, bytes_taken=()):
        self.page, self.log, self.clears_on = page, log, clears_on
        self.solve_error = solve_error
        self.bytes_taken = list(bytes_taken)
        self.solves = 0

    def solve(self):
        self.solves += 1
        self.log.append(("solve", self.solves))
        if self.clears_on == self.solves:
            self.page.challenge[self.page.url] = 0
            self.page._render()
        if self.solve_error:
            raise self.solve_error

    def take_bytes(self):
        return self.bytes_taken.pop(0) if self.bytes_taken else 0


class SeleniumSessionTests(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.driver = None

    def make(self, *, challenge=None, challenge_page=CLOUDFLARE, clears_on=None, solve_error=None, goto_error=None,
             bytes_taken=(), load_error=None, exits=None, **kwargs):
        """`goto_error`: raised by the page's `goto` of `URL` (Playwright navigates)."""
        def launch(options):
            self.log.append(("launch", options))
            page = SbPage(self.log, challenge={URL: challenge} if challenge else None, challenge_page=challenge_page,
                          exit=exits)
            page.load_error = load_error
            if goto_error:
                real_goto = page.goto

                def goto(url, *args, **kw):
                    if url == URL:
                        raise goto_error
                    return real_goto(url, *args, **kw)
                page.goto = goto
            self.driver = FakeDriver(page, self.log, clears_on, solve_error, bytes_taken)
            return (lambda: self.log.append(("close", None))), page, self.driver
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        self.addCleanup(lock.close)
        session = sb.BrowserSession("t", lock=lock, engine="seleniumbase", launcher=launch, **kwargs)
        self.addCleanup(session.close)
        return session

    def events(self, name):
        return [e for e in self.log if e[0] == name]

    def ticks_before(self, marker):
        count = 0
        for entry in self.log:
            if entry == marker:
                return count
            count += entry[0] == "tick"
        raise AssertionError(f"{marker} not in the log")

    # --- options and navigation ---

    def test_options_name_the_proxy_and_the_profile(self):
        self.assertEqual(self.make().options(), {})
        options = self.make(proxy_url=PROXY, user_data_dir="/tmp/p", launch_options={"sandbox": True}).options()
        self.assertEqual(options, {"proxy_url": PROXY, "user_data_dir": "/tmp/p", "sandbox": True})
        self.assertEqual(self.make(launch_options={"binary_location": "/y/chrome"}).options(),
                         {"binary_location": "/y/chrome"})

    def test_get_navigates_by_playwright_not_the_driver(self):
        # SeleniumBase's own goto stalls under a context-wide route (live check 12-13): navigation stays Playwright's.
        session = self.make()
        session.open()
        read = session.get(URL)
        self.assertIn(("goto", URL), self.log)
        self.assertFalse(hasattr(self.driver, "goto") or hasattr(sb._SeleniumDriver, "goto"))
        self.assertEqual((read.status_code, read.site_status, read.challenged), (200, 200, False))
        self.assertIs(session._driver, self.driver)

    def test_reloads_go_through_playwright_in_the_retry_loop(self):
        session = self.make(challenge=FOREVER, challenge_wait_s=1, challenge_retries=1)
        session.open()
        read = session.get(URL)
        self.assertIn(("reload", URL), self.log)
        self.assertFalse(hasattr(sb._SeleniumDriver, "reload"))
        self.assertTrue(read.challenged and read.status_code == 403)

    def test_waits_for_the_load_event_before_reading(self):
        session = self.make()
        session.open()
        session.get(URL)
        self.assertIn(("load_state", "load", sb.READY_WAIT_S * 1000), self.log)

    def test_a_failed_load_wait_reads_anyway(self):
        session = self.make(load_error=TimeoutError("30000ms exceeded"))
        session.open()
        read = session.get(URL)   # the load wait timed out; the page is read anyway
        self.assertEqual((read.status_code, read.text), (200, f"<p>{URL}</p>"))
        self.assertEqual(session.errors, 0)

    def test_a_two_tuple_launcher_has_no_driver(self):
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        self.addCleanup(lock.close)
        log = []
        page = FakePage(log)
        session = sb.BrowserSession("t", lock=lock, engine="seleniumbase",
                                    launcher=lambda options: ((lambda: None), page))
        self.addCleanup(session.close)
        session.open()
        self.assertIsNone(session._driver)
        session.get(URL)
        self.assertIn(("goto", URL), log)

    # --- the solver ---

    def test_a_challenge_that_clears_by_itself_is_not_solved(self):
        session = self.make(challenge=2)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 0)
        self.assertFalse(read.challenged)

    def test_solves_at_four_seconds_and_passes(self):
        session = self.make(challenge=FOREVER, clears_on=1, challenge_wait_s=30)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 1)
        self.assertEqual(self.ticks_before(("solve", 1)), sb.SOLVE_AFTER_S)
        self.assertFalse(read.challenged)
        self.assertEqual(read.status_code, 200)

    def test_solves_again_after_the_wait_and_then_reports_blocked(self):
        session = self.make(challenge=FOREVER, challenge_wait_s=6, challenge_retries=0)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, sb.SOLVES)
        self.assertEqual(self.ticks_before(("solve", 1)), 4)
        self.assertEqual(self.ticks_before(("solve", 2)), 4 + 6)
        self.assertEqual(len(self.events("tick")), 4 + 6 + 6)
        self.assertTrue(read.challenged)
        self.assertEqual(read.status_code, 403)

    def test_the_second_solve_can_clear_it(self):
        session = self.make(challenge=FOREVER, clears_on=2, challenge_wait_s=5, challenge_retries=0)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 2)
        self.assertFalse(read.challenged)

    def test_each_wait_gets_its_own_two_solves(self):
        session = self.make(challenge=FOREVER, challenge_wait_s=3, challenge_retries=1)
        session.open()
        session.get(URL)
        self.assertEqual(self.driver.solves, 2 * sb.SOLVES)   # the first wait and the wait after the reload

    def test_a_solve_that_raises_counts_and_the_wait_goes_on(self):
        session = self.make(challenge=FOREVER, solve_error=RuntimeError(f"cdp {PROXY}"), challenge_wait_s=3,
                            challenge_retries=0, proxy_url=PROXY)
        session.open()
        with self.assertLogs("browser_lease", level=logging.WARNING) as logs:
            read = session.get(URL)
        self.assertEqual(self.driver.solves, sb.SOLVES)
        self.assertTrue(read.challenged)
        text = "\n".join(r.getMessage() for r in logs.records)
        self.assertIn("challenge solve failed", text)
        self.assertNotIn("s3cretpw", text)

    def test_a_ddos_guard_page_is_waited_on_not_solved(self):
        session = self.make(challenge=FOREVER, challenge_page=DDOS, challenge_wait_s=10, challenge_retries=0)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 0)
        self.assertEqual(len(self.events("tick")), 10)   # the same total wait as without a driver
        self.assertTrue(read.challenged)

    def test_a_manual_check_is_reported_at_once_without_a_solve(self):
        session = self.make(challenge=FOREVER, challenge_page=MANUAL, challenge_wait_s=30, challenge_retries=0)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 0)
        self.assertEqual(len(self.events("tick")), 0)
        self.assertTrue(read.challenged)

    def test_no_wait_means_no_solve(self):
        session = self.make(challenge=FOREVER, challenge_wait_s=0, challenge_retries=0)
        session.open()
        read = session.get(URL)
        self.assertEqual(self.driver.solves, 0)
        self.assertTrue(read.challenged)

    # --- the relay's bytes ---

    def test_relay_bytes_reach_bytes_on_a_pass_not_through_request_sizes(self):
        session = self.make(proxy_url=PROXY, count_bytes=True, bytes_taken=[1200, 300])
        session.open()
        self.assertNotIn("requestfinished", session.page.handlers)
        session.get(URL)
        self.assertEqual(session.bytes, 1200)
        session.close()   # the rest of the launch counts at _shut
        self.assertEqual(session.bytes, 1500)

    def test_relay_bytes_reach_bytes_when_get_raises(self):
        session = self.make(proxy_url=PROXY, count_bytes=True, bytes_taken=[900], goto_error=RuntimeError("net::ERR"))
        session.open()
        with self.assertRaises(RuntimeError):
            session.get(URL)
        self.assertEqual((session.bytes, session.errors), (900, 1))

    def test_the_exit_check_bytes_count_and_it_uses_the_page(self):
        trace = "ip=1.2.3.4\nloc=US\n"
        session = self.make(proxy_url=PROXY, count_bytes=True, bytes_taken=[400, 1000],
                            exit_countries=("US",), exits={"example.test": trace})
        session.open()
        session.get(URL)
        self.assertIn(("goto", "https://example.test" + sb.EXIT_TRACE_PATH), self.log)   # page.goto, not the driver
        self.assertEqual(session.exit_country, "US")
        self.assertEqual(session.bytes, 1400)

    def test_no_proxy_counts_request_sizes_as_before(self):
        session = self.make(count_bytes=True, bytes_taken=[999])
        session.open()
        self.assertIn("requestfinished", session.page.handlers)
        session.get(URL)
        session.close()
        self.assertEqual(session.bytes, 0)   # the driver's count is not read without a proxy

    def test_bytes_stay_zero_without_count_bytes(self):
        session = self.make(proxy_url=PROXY, bytes_taken=[999])
        session.open()
        session.get(URL)
        session.close()
        self.assertEqual(session.bytes, 0)


if __name__ == "__main__":
    unittest.main()
