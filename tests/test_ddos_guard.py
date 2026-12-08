"""DDoS-Guard interstitials as challenges (Base #18). Synthetic pages: no site names. No browser is started."""
import tempfile
import unittest

from browser_lease import session as sb
from test_session import fake_launcher

PAGE = ("DDoS-Guard", "<html><head><title>DDoS-Guard</title></head><body>Checking your browser</body></html>",
        "Checking your browser")
MANUAL = ("DDOS-GUARD", "<html><head><title>DDOS-GUARD</title></head><body>x</body></html>",
          "We could not verify your browser automatically. Please click the button.")
# A localized interstitial: the title says nothing, the challenge script's path does.
SCRIPT_ONLY = ("Vérification", '<html><head><title>Vérification</title>'
               '<script src="/.well-known/ddos-guard/js-challenge/index.js"></script></head><body>x</body></html>', "x")
URL = "https://site-a/page"


class DdosGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def session(self, log, **kwargs):
        page_args = {k: kwargs.pop(k) for k in ("statuses", "challenge", "challenge_page") if k in kwargs}
        lock = sb.HostLock("t", directory=self.temp.name, poll_s=0.01)
        session = sb.BrowserSession("t", lock=lock, launcher=fake_launcher(log, **page_args), **kwargs)
        self.addCleanup(session.close)
        return session

    def count_waits(self, session):
        session.open()
        waits, original = [], session.page.wait_for_timeout
        session.page.wait_for_timeout = lambda ms: (waits.append(ms), original(ms))[1]
        return waits

    def test_title_that_stays_is_403_challenged(self):
        session = self.session([], challenge={URL: 10 ** 6}, challenge_page=PAGE, challenge_wait_s=3)
        reply = session.get(URL)
        self.assertEqual((reply.status_code, reply.challenged), (403, True))

    def test_title_that_clears_returns_the_later_documents_status(self):
        session = self.session([], challenge={URL: 3}, challenge_page=PAGE, statuses={URL: 200}, challenge_wait_s=10)
        reply = session.get(URL)
        self.assertEqual((reply.status_code, reply.challenged, reply.site_status), (200, False, 200))
        self.assertIn(URL, reply.text)

    def test_manual_check_returns_at_once_without_waiting(self):
        session = self.session([], challenge={URL: 10 ** 6}, challenge_page=MANUAL, challenge_wait_s=45)
        waits = self.count_waits(session)
        reply = session.get(URL)
        self.assertEqual((reply.status_code, reply.challenged), (403, True))
        self.assertNotIn(1000, waits)   # no 1 s challenge polls; the one reload still ran

    def test_manual_check_still_reloads_challenge_retries_times(self):
        log = []
        session = self.session(log, challenge={URL: 10 ** 6}, challenge_page=MANUAL, challenge_retries=2)
        session.get(URL)
        self.assertEqual([e for e in log if e[0] == "reload"], [("reload", URL)] * 2)

    def test_normal_page_mentioning_ddos_guard_is_200(self):
        reply = self.session([]).get("https://site-a/ddos-guard-review")
        self.assertEqual((reply.status_code, reply.challenged), (200, False))

    def test_challenge_script_path_without_the_title_is_a_challenge(self):
        session = self.session([], challenge={URL: 10 ** 6}, challenge_page=SCRIPT_ONLY, challenge_wait_s=2)
        reply = session.get(URL)
        self.assertEqual((reply.status_code, reply.challenged), (403, True))
