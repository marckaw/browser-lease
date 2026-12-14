"""`launch_seleniumbase` with `sb_cdp.Chrome`, `sync_playwright`, `Xvfb` and the relay faked. No browser, no display."""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from types import ModuleType, SimpleNamespace

from browser_lease import session as sb

PROXY = f"http://{'alice:s3cretpw'}@proxy.test:8000"


class Env:
    """The fakes of one test, sharing one event list."""

    def __init__(self, test):
        self.test = test
        self.events, self.chrome_calls, self.seen = [], [], {}
        self.chrome_error = self.connect_error = self.stop_error = self.browser_close_error = None
        self.pages = [object()]
        self.executable_path = sys.executable   # any file that exists
        env = self

        class FakeChrome:
            def __init__(self, **kwargs):
                env.chrome_calls.append(kwargs)
                env.seen = {"argv": list(sys.argv), "display": os.environ.get("DISPLAY"),
                            "tmpdir": os.environ.get("TMPDIR")}
                if env.chrome_error:
                    raise env.chrome_error
                env.events.append("chrome.start")
                self.driver = SimpleNamespace(stop=self._stop)

            def _stop(self):
                env.events.append("chrome.stop")
                if env.stop_error:
                    raise env.stop_error

            def get_endpoint_url(self):
                return "http://127.0.0.1:9333"

            def goto(self, url):
                env.events.append(("goto", url))

            def reload(self):
                env.events.append("reload")

            def solve_captcha(self):
                env.events.append("solve")

        class FakeBrowser:
            contexts = [SimpleNamespace(pages=env.pages)]

            def close(self):
                env.events.append("browser.close")
                if env.browser_close_error:
                    raise env.browser_close_error

        class FakePlaywright:
            def __init__(self):
                self.chromium = SimpleNamespace(connect_over_cdp=self._connect, executable_path=env.executable_path)

            def _connect(self, url):
                env.events.append(("connect", url))
                if env.connect_error:
                    raise env.connect_error
                return FakeBrowser()

            def stop(self):
                env.events.append("playwright.stop")

        class FakeXvfb:
            display = ":77"

            def __init__(self):
                env.events.append("xvfb.start")

            def close(self):
                env.events.append("xvfb.close")

        class FakeRelay:
            def __init__(self, url):
                env.events.append(("relay.new", url))

            def start(self):
                env.events.append("relay.start")
                return 4321

            def take_bytes(self):
                return 7

            def close(self):
                env.events.append("relay.close")

        modules = {"seleniumbase": ModuleType("seleniumbase"), "playwright": ModuleType("playwright"),
                   "playwright.sync_api": ModuleType("playwright.sync_api")}
        modules["seleniumbase"].sb_cdp = SimpleNamespace(Chrome=FakeChrome)
        class FakeManager:
            def start(self):
                return FakePlaywright()

            def __enter__(self):
                env.events.append("playwright.path")
                return FakePlaywright()

            def __exit__(self, *exc):
                env.events.append("playwright.path.stop")

        modules["playwright.sync_api"].sync_playwright = FakeManager
        patches = [unittest.mock.patch.dict(sys.modules, modules),
                   unittest.mock.patch.object(sb, "Xvfb", FakeXvfb),
                   unittest.mock.patch.object(sb.proxy_lib, "Relay", FakeRelay),
                   unittest.mock.patch.object(sb, "_chrome_tree", lambda profile, roots=(): {123: 1}),
                   unittest.mock.patch.object(sb, "_kill_survivors", lambda tree, wait_s=0: env.events.append(("kill", tree)))]
        for patch in patches:
            patch.start()
            test.addCleanup(patch.stop)

    def launch(self, **options):
        options.setdefault("binary_location", "/x/chrome")
        return sb.launch_seleniumbase(options)

    def folders(self):
        return sorted(Path(tempfile.gettempdir()).glob("browser-lease-sb-*"))


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)
        self.before = set(self.env.folders())
        self.addCleanup(self.cleanup_folders)

    def cleanup_folders(self):
        for folder in set(self.env.folders()) - self.before:
            shutil.rmtree(folder, ignore_errors=True)

    def leftovers(self):
        return set(self.env.folders()) - self.before

    def test_every_keyword_is_passed_explicitly(self):
        close, page, _driver = self.env.launch()
        (call,) = self.env.chrome_calls
        profile = call["user_data_dir"]
        self.assertTrue(profile.endswith("/profile") and "browser-lease-sb-" in profile)
        self.assertEqual({k: v for k, v in call.items() if k != "user_data_dir"},
                         {"binary_location": "/x/chrome", "headed": True, "xvfb": False, "sandbox": False,
                          "lang": "en-US", "proxy": None})
        self.assertIs(page, self.env.pages[0])
        self.assertIn(("connect", "http://127.0.0.1:9333"), self.env.events)
        close()

    def test_argv_display_and_tmpdir_are_set_during_the_call_and_restored(self):
        argv, display, tmpdir = list(sys.argv), os.environ.get("DISPLAY"), os.environ.get("TMPDIR")
        sys.argv = [sys.argv[0], "--proxy", "evil:1", "--headed"]
        self.addCleanup(setattr, sys, "argv", argv)
        close, _page, _driver = self.env.launch()
        self.assertEqual(self.env.seen["argv"], [argv[0]])
        self.assertEqual(self.env.seen["display"], ":77")
        self.assertTrue(Path(self.env.seen["tmpdir"]).name.startswith("browser-lease-sb-"))
        self.assertEqual(sys.argv, [argv[0], "--proxy", "evil:1", "--headed"])
        self.assertEqual((os.environ.get("DISPLAY"), os.environ.get("TMPDIR")), (display, tmpdir))
        close()

    def test_environment_restored_when_chrome_raises(self):
        argv, display, tmpdir = list(sys.argv), os.environ.get("DISPLAY"), os.environ.get("TMPDIR")
        self.env.chrome_error = RuntimeError("no chrome")
        with self.assertRaises(RuntimeError):
            self.env.launch()
        self.assertEqual((sys.argv, os.environ.get("DISPLAY"), os.environ.get("TMPDIR")), (argv, display, tmpdir))
        self.assertIn("xvfb.close", self.env.events)
        self.assertEqual(self.leftovers(), set())

    def test_default_chrome_is_playwrights_chromium(self):
        close, _page, _driver = sb.launch_seleniumbase({})
        self.assertEqual(self.env.chrome_calls[0]["binary_location"], sys.executable)
        # The path Playwright stops before SeleniumBase starts (a running one breaks SeleniumBase's loop).
        self.assertEqual(self.env.events[:3], ["playwright.path", "playwright.path.stop", "xvfb.start"])
        close()

    def test_missing_playwright_chromium_names_the_install_and_closes(self):
        self.env.executable_path = "/nonexistent/chrome-linux64/chrome"
        with self.assertRaises(RuntimeError) as raised:
            sb.launch_seleniumbase({})
        self.assertIn("playwright install chromium", str(raised.exception))
        self.assertEqual(self.env.chrome_calls, [])
        self.assertIn("playwright.path.stop", self.env.events)
        self.assertEqual(self.leftovers(), set())

    def test_launch_options_win(self):
        close, _page, _driver = self.env.launch(sandbox=True, lang="de-DE", binary_location="/y/chrome", tzone="UTC")
        call = self.env.chrome_calls[0]
        self.assertEqual((call["sandbox"], call["lang"], call["binary_location"], call["tzone"]),
                         (True, "de-DE", "/y/chrome", "UTC"))
        close()

    def test_a_given_profile_is_used_and_kept(self):
        profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, profile, True)
        close, _page, _driver = self.env.launch(user_data_dir=profile)
        self.assertEqual(self.env.chrome_calls[0]["user_data_dir"], profile)
        close()
        self.assertTrue(Path(profile).is_dir())
        self.assertEqual(self.leftovers(), set())

    def test_a_proxy_goes_through_the_relay_and_keeps_its_credentials_out_of_the_call(self):
        close, _page, driver = self.env.launch(proxy_url=PROXY)
        self.assertEqual(self.env.chrome_calls[0]["proxy"], "127.0.0.1:4321")
        self.assertNotIn("s3cretpw", repr(self.env.chrome_calls))
        self.assertEqual(driver.take_bytes(), 7)
        close()
        self.assertIn("relay.close", self.env.events)

    def test_driver_methods(self):
        close, _page, driver = self.env.launch()
        driver.solve()
        self.assertEqual(self.env.events[-1], "solve")
        self.assertEqual(driver.take_bytes(), 0)   # no proxy, no relay
        close()

    def test_close_runs_in_order_and_cleans_up(self):
        close, _page, _driver = self.env.launch(proxy_url=PROXY)
        folder = Path(self.env.seen["tmpdir"])
        self.env.events.clear()
        close()
        self.assertEqual(self.env.events, ["browser.close", "playwright.stop", "chrome.stop", ("kill", {123: 1}),
                                           "xvfb.close", "relay.close"])
        self.assertFalse(folder.exists())
        self.env.events.clear()
        close()   # idempotent
        self.assertEqual(self.env.events, [])

    def test_close_runs_every_step_when_an_early_one_raises(self):
        self.env.browser_close_error = RuntimeError(f"gone {PROXY}")
        self.env.stop_error = RuntimeError("stuck")
        close, _page, _driver = self.env.launch(proxy_url=PROXY)
        self.env.events.clear()
        with self.assertLogs("browser_lease", level=logging.WARNING) as logs:
            close()
        self.assertEqual(self.env.events, ["browser.close", "playwright.stop", "chrome.stop", ("kill", {123: 1}),
                                           "xvfb.close", "relay.close"])
        text = "\n".join(r.getMessage() for r in logs.records)
        self.assertIn("playwright disconnect", text)
        self.assertNotIn("s3cretpw", text)
        self.assertEqual(self.leftovers(), set())

    def test_a_failed_attach_closes_everything_and_raises(self):
        self.env.connect_error = RuntimeError("cdp refused")
        with self.assertRaises(RuntimeError) as raised:
            self.env.launch(proxy_url=PROXY)
        self.assertEqual(str(raised.exception), "cdp refused")
        self.assertEqual(self.env.events[-5:], ["playwright.stop", "chrome.stop", ("kill", {123: 1}), "xvfb.close",
                                                "relay.close"])
        self.assertEqual(self.leftovers(), set())

    def test_an_attached_chrome_with_no_page_closes_everything(self):
        self.env.pages.clear()
        with self.assertRaises(RuntimeError) as raised:
            self.env.launch()
        self.assertIn("no page", str(raised.exception))
        self.assertIn("chrome.stop", self.env.events)
        self.assertIn("xvfb.close", self.env.events)

    def test_a_failed_xvfb_leaves_no_folder(self):
        def broken():
            raise RuntimeError("engine 'seleniumbase' needs Xvfb (apt install xvfb)")
        with unittest.mock.patch.object(sb, "Xvfb", broken), self.assertRaises(RuntimeError):
            self.env.launch()
        self.assertEqual(self.leftovers(), set())
        self.assertEqual(self.env.chrome_calls, [])

    def test_missing_packages_give_the_install_hint(self):
        with unittest.mock.patch.dict(sys.modules, {"seleniumbase": None}), self.assertRaises(RuntimeError) as raised:
            self.env.launch()
        self.assertEqual(str(raised.exception), "engine 'seleniumbase' needs: pip install browser-lease[seleniumbase]")


class ProcessTests(unittest.TestCase):
    """The /proc helpers, with real (harmless) processes."""

    def test_tree_finds_the_chrome_and_its_children_and_kill_ends_them(self):
        profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, profile, True)
        # a parent whose command line carries the profile, and a child that does not
        parent = subprocess.Popen(["sh", "-c", "sleep 60 & wait", "sh", f"--user-data-dir={profile}"])
        self.addCleanup(parent.kill)
        deadline = time.monotonic() + 3
        tree = {}
        while len(tree) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
            tree = sb._chrome_tree(profile)
        self.assertIn(parent.pid, tree)
        self.assertEqual(len(tree), 2)
        self.assertNotIn(os.getpid(), tree)
        self.assertTrue(all(sb._process_alive(pid, start) for pid, start in tree.items()))
        self.assertFalse(sb._process_alive(parent.pid, tree[parent.pid] + 1))   # a reused pid is not the same process
        sb._kill_survivors(tree, wait_s=0.2)
        parent.wait(3)
        deadline = time.monotonic() + 3
        while any(sb._process_alive(pid, start) for pid, start in tree.items()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(any(sb._process_alive(pid, start) for pid, start in tree.items()))

    def test_tree_is_empty_when_nothing_runs_on_the_profile(self):
        self.assertEqual(sb._chrome_tree("/nonexistent/profile-for-a-test"), {})


if __name__ == "__main__":
    unittest.main()
