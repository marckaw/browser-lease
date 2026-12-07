"""Proxy URL lookup, masking and the monthly usage tally."""
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from browser_lease import proxy as sp


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("BROWSER_LEASE_PROXY")}
        env[sp.DIR_ENV] = str(self.dir)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_file_then_env(self):
        self.assertIsNone(sp.proxy_url(1))
        self.assertFalse(sp.configured())
        (self.dir / "proxy_url_1.txt").write_text(f"http://{'user-1__cr.us:pa%40ss'}@gw.example.com:823\n")
        self.assertEqual(sp.proxy_url("1"), f"http://{'user-1__cr.us:pa%40ss'}@gw.example.com:823")
        self.assertTrue(sp.configured())
        os.environ["BROWSER_LEASE_PROXY_URL_1"] = "http://other:secret@h:1"
        self.assertEqual(sp.proxy_url(1), "http://other:secret@h:1")
        self.assertIsNone(sp.proxy_url(3))
        self.assertIsNone(sp.proxy_url(None))

    def test_mask(self):
        (self.dir / "proxy_url_2.txt").write_text(f"http://{'longuser:pa%40ss'}@gw.example.com:823")
        text = f"ProxyError http://{'longuser:pa%40ss'}@gw.example.com:823 failed for longuser with pa@ss"
        self.assertEqual(sp.mask(text), "ProxyError http://***@gw.example.com:823 failed for *** with ***")
        self.assertEqual(sp.mask("user abc here", ["http://abc:defg@h"]), "user abc here")   # under 4 characters stays

    def test_playwright_form(self):
        self.assertEqual(sp.playwright_proxy(f"http://{'u%3Ax:p%40ss'}@gw.example.com:823"),
                         {"server": "http://gw.example.com:823", "username": "u:x", "password": "p@ss"})
        self.assertEqual(sp.playwright_proxy("socks5://h"), {"server": "socks5://h"})
        with self.assertRaises(ValueError):
            sp.playwright_proxy("not a url")
        self.assertEqual(sp.requests_proxies("http://h:1"), {"http": "http://h:1", "https": "http://h:1"})


class TallyTests(unittest.TestCase):
    def setUp(self):
        self.store = {}

        def update(key, change):
            self.store[key] = change(self.store.get(key))
        self.tally = sp.UsageTally(update, self.store.get)

    def test_month_follows_the_given_zone(self):
        # 03:30 UTC on Dec 1 is 10:30 pm on Nov 30 in New York.
        moment = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
        self.assertEqual(sp.month_key(moment, ZoneInfo("UTC")), "proxyuse:2026-12")
        self.assertEqual(sp.month_key(moment, ZoneInfo("America/New_York")), "proxyuse:2026-11")

    def test_the_tally_uses_its_zone_and_defaults_to_the_local_one(self):
        store = {}
        tally = sp.UsageTally(lambda key, change: store.__setitem__(key, change(store.get(key))), store.get,
                              tz=ZoneInfo("America/New_York"))
        moment = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
        tally.record(slot=1, source="s", kind="k", nbytes=7, now=moment)
        self.assertEqual(list(store), ["proxyuse:2026-11"])
        self.assertEqual(tally.month_bytes(now=moment), 7)
        local = moment.astimezone().strftime("%Y-%m")
        self.assertEqual(sp.month(moment), local)

    def test_record_and_summary(self):
        now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
        self.tally.record_response(slot=1, source="a", kind="detail",
                                   response=SimpleNamespace(status_code=429, content=b"x" * 10), now=now)
        self.tally.record_response(slot=1, source="a", kind="search",
                                   response=SimpleNamespace(status_code=200, content=None, text="abc"), now=now)
        self.tally.record(slot=1, source="b", kind="browser", nbytes=2_200_000, now=now)
        self.tally.record(slot="2", source="b", kind="browser", nbytes=1_000_000, now=now)
        data = json.loads(self.store["proxyuse:2026-12"])
        self.assertEqual(data["1"]["a"]["detail"], {"requests": 1, "bytes": 10, "throttled": 1})
        self.assertEqual(sp.usage_summary(data, "a"), {"1": {"requests": 2, "bytes": 13, "throttled": 1, "mb": 0.0}})
        self.assertEqual(sp.usage_summary(data)["1"]["bytes"], 2_200_013)
        self.assertEqual(self.tally.month_bytes("b", now), 3_200_000)

    def test_record_never_raises(self):
        def broken(_key, _change):
            raise RuntimeError("db locked http://u:secretpw@h:1")
        with self.assertLogs("browser_lease", "WARNING") as logged:
            sp.UsageTally(broken).record(slot=1, source="c", kind="search", nbytes=1)
        self.assertNotIn("secretpw", logged.output[0])

    def test_bad_stored_json_starts_over(self):
        self.store["proxyuse:2026-12"] = "not json"
        now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
        self.tally.record(slot=1, source="c", kind="search", nbytes=5, now=now)
        self.assertEqual(self.tally.month_bytes(now=now), 5)


if __name__ == "__main__":
    unittest.main()
