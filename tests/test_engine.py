"""Engine choice: `engine="invisible"` options, its launcher with a fake `invisible_playwright` module, holder.json and
the byte-count warning. No browser is started."""
import json
import unittest.mock
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

from browser_lease import session as sb
from test_session import fake_launcher


class FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.new_pages = 0

    def new_page(self):
        self.new_pages += 1
        page = object()
        self.pages.append(page)
        return page


def fake_module(calls, pages=None, fail_enter=False):
    """A fake `invisible_playwright.sync_api`; `calls` records constructor options and the context's life."""
    class InvisiblePlaywright:
        def __init__(self, **options):
            calls.append(("init", options))
            self.options = options

        def __enter__(self):
            calls.append(("enter", sorted(Path(self.options["profile_dir"]).iterdir())))
            if fail_enter:
                raise RuntimeError("no page")
            self.ctx = FakeContext([] if pages is None else pages)
            return self.ctx

        def __exit__(self, *exc):
            calls.append(("exit", None))

    package, api = ModuleType("invisible_playwright"), ModuleType("invisible_playwright.sync_api")
    api.InvisiblePlaywright = InvisiblePlaywright
    package.sync_api = api
    return {"invisible_playwright": package, "invisible_playwright.sync_api": api}


class EngineOptionsTests(unittest.TestCase):
    def make(self, **kwargs):
        lock = sb.HostLock("t", directory=tempfile.mkdtemp())
        self.addCleanup(lock.close)
        return sb.BrowserSession("t", lock=lock, launcher=lambda options: None, **kwargs)

    def test_unknown_engine_raises(self):
        with self.assertRaises(ValueError):
            sb.BrowserSession("t", engine="chrome")

    def test_engines_constant(self):
        self.assertEqual(sb.ENGINES, ("camoufox", "invisible", "seleniumbase"))

    def test_camoufox_options_unchanged(self):
        self.assertEqual(self.make().options(), {"headless": True, "humanize": True, "os": "windows"})

    def test_invisible_options_plain(self):
        self.assertEqual(self.make(engine="invisible").options(),
                         {"headless": True, "show_cursor": False, "preload_newtab": False})

    def test_invisible_options_with_proxy_and_profile(self):
        options = self.make(engine="invisible", proxy_url=f"http://{'user:pw'}@proxy.example:8000",
                            user_data_dir="/tmp/profile-x").options()
        self.assertEqual(options["proxy"], {"server": "http://proxy.example:8000", "username": "user", "password": "pw"})
        self.assertEqual((options["locale"], options["profile_dir"]), ("en-US", "/tmp/profile-x"))
        for key in ("geoip", "os", "humanize", "persistent_context", "user_data_dir"):
            self.assertNotIn(key, options)

    def test_invisible_launch_options_win(self):
        options = self.make(engine="invisible", launch_options={"show_cursor": True, "extra": 1}).options()
        self.assertEqual((options["show_cursor"], options["extra"]), (True, 1))

    def test_default_launcher_follows_engine(self):
        for engine, launcher in (("camoufox", sb.launch_camoufox), ("invisible", sb.launch_invisible)):
            lock = sb.HostLock("t", directory=tempfile.mkdtemp())
            self.addCleanup(lock.close)
            self.assertIs(sb.BrowserSession("t", lock=lock, engine=engine)._launcher, launcher)


class LaunchInvisibleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.calls = []

    def modules(self, **kwargs):
        patcher = unittest.mock.patch.dict(sys.modules, fake_module(self.calls, **kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_temp_profile_made_and_removed_on_close(self):
        self.modules()
        close, page = sb.launch_invisible({"headless": True})
        (_, options), (_, listing) = self.calls[0], self.calls[1]
        profile = Path(options["profile_dir"])
        self.assertTrue(profile.name.startswith("browser-lease-invisible-"))
        self.assertEqual(listing, [])   # nothing written into the profile before the launch
        self.assertIsNotNone(page)   # no page in the context: a new one is made
        close()
        self.assertFalse(profile.exists())
        self.assertEqual(self.calls[-1], ("exit", None))

    def test_existing_page_is_used(self):
        existing = object()
        self.modules(pages=[existing])
        _close, page = sb.launch_invisible({})
        self.assertIs(page, existing)

    def test_given_profile_kept(self):
        self.modules()
        profile = Path(self.temp.name) / "p"
        profile.mkdir()
        (profile / "prefs.js").write_text('user_pref("a.b", 1);\n')
        close, _page = sb.launch_invisible({"profile_dir": str(profile)})
        close()
        self.assertEqual((profile / "prefs.js").read_text(), 'user_pref("a.b", 1);\n')

    def test_missing_package_message(self):
        blocked = {"invisible_playwright": None, "invisible_playwright.sync_api": None}
        with (unittest.mock.patch.dict(sys.modules, blocked),
              self.assertRaisesRegex(RuntimeError, r"pip install browser-lease\[invisible\]")):
            sb.launch_invisible({})

    def test_failed_start_closes_browser_and_removes_temp_profile(self):
        self.modules(fail_enter=True)
        with self.assertRaises(RuntimeError):
            sb.launch_invisible({})
        profile = Path(self.calls[0][1]["profile_dir"])
        self.assertFalse(profile.exists())

    def test_page_failure_closes_the_browser(self):
        class BadContext:
            pages = []

            def new_page(self):
                raise RuntimeError("no page")
        self.modules()
        sys.modules["invisible_playwright.sync_api"].InvisiblePlaywright.__enter__ = lambda self: BadContext()
        with self.assertRaises(RuntimeError):
            sb.launch_invisible({})
        self.assertEqual(self.calls[-1], ("exit", None))
        self.assertFalse(Path(self.calls[0][1]["profile_dir"]).exists())


class EngineSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def session(self, **kwargs):
        lock = sb.HostLock("t", directory=self.temp.name, poll_s=0.01)
        session = sb.BrowserSession("t", lock=lock, launcher=fake_launcher([]), **kwargs)
        self.addCleanup(session.close)
        return session

    def test_holder_json_names_the_engine(self):
        for engine in ("camoufox", "invisible"):
            with self.session(engine=engine):
                record = json.loads((Path(self.temp.name) / "holder.json").read_text())
                self.assertEqual(record["engine"], engine)

    def test_count_bytes_warns_once_per_session_with_invisible(self):
        session = self.session(engine="invisible", count_bytes=True)
        with self.assertLogs("browser_lease", logging.WARNING) as logged:
            session.open()
            session.restart()
        self.assertEqual(len([m for m in logged.output if "no request sizes" in m]), 1)
        self.assertEqual(session.bytes, 0)

    def test_no_warning_for_camoufox_or_without_count_bytes(self):
        for kwargs in ({"count_bytes": True}, {"engine": "invisible"}):
            with self.assertNoLogs("browser_lease", logging.WARNING), self.session(**kwargs):
                pass
