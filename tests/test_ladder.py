"""The escalation ladder: rungs, route memory, streak and guard, retries, the proxy rung, low memory, read-ahead.

No real browser: a fake session plays each try, and routes and tries live in an in-memory SQLite database."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from browser_lease import (
    BrowserBusy, ExitNotAllowed, Ladder, LowMemory, Policy, ProxyRung, Read, ReadAhead, SqliteRouteStore, Try,
    UsageTally,
)
from browser_lease.ladder import default_document, default_domain_of

PROXY = f"http://{'user123:secret99'}@proxy.example:823"
PAGE = "<p>" + "A long enough page of real text. " * 20 + "</p>"
CHALLENGE = (True, 403, "Just a moment...", "Just a moment...")
PASS = (False, 200, "A page", PAGE)
NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


class FakePage:
    def __init__(self, session):
        self.session = session

    def title(self):
        return self.session.current[2]

    def inner_text(self, selector):
        return self.session.current[3]

    def content(self):
        return f"<html><body>{self.session.current[3]}</body></html>"


class FakeSession:
    """Plays `script`: one (challenged, site_status, title, text) per page load. With a proxy, each load also reads an
    exit: `exits` holds one (ip, country) or an exception per load."""

    engine: str   # declared only: set by `Env.session` where a test needs it, so the default exercises the NULL path

    def __init__(self, proxy_url, script, opened, low_memory=None, exits=None):
        self.proxy_url, self.script, self.opened, self.low_memory = proxy_url, script, opened, low_memory
        self.page, self.bytes, self.restarts, self.current = FakePage(self), 0, 0, None
        self.exits, self.exit_ip, self.exit_country = exits, None, None

    def __enter__(self):
        if self.low_memory:
            raise self.low_memory
        self.opened.append(self.proxy_url)
        return self

    def __exit__(self, *exc):
        return False

    def restart(self):
        self.restarts += 1

    def get(self, url):
        if self.proxy_url:
            exit_ = self.exits.pop(0) if self.exits else (f"203.0.113.{len(self.opened) + self.restarts}", "US")
            self.bytes += 900
            if isinstance(exit_, Exception):
                raise exit_
            self.exit_ip, self.exit_country = exit_
        self.current = self.script.pop(0)
        self.bytes += 2_000_000 if self.proxy_url else 0
        return SimpleNamespace(challenged=self.current[0], site_status=self.current[1])

    def mask(self, text):
        return str(text).replace("secret99", "***")


def classify(reply, title, text):
    if reply.challenged:
        return "blocked"
    if reply.site_status in (404, 410):
        return "not_found"
    if reply.site_status == 429:
        return "error"
    if reply.site_status in (401, 403) or "access denied" in text.lower():
        return "blocked"
    return "thin" if len(text) < 200 else "passed"


class Env:
    """One ladder over an in-memory database, with its fake browser."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)

        @contextmanager
        def connect():
            yield self.conn
        self.store = SqliteRouteStore(connect)
        self.conn.executescript(self.store.schema())
        self.stored = {}
        self.tally = UsageTally(lambda key, change: self.stored.__setitem__(key, change(self.stored.get(key))),
                                self.stored.get)
        self.refusal, self.opened, self.script, self.factory_args = None, [], [], []
        self.low_memory, self.exits = None, None
        self.engines = {}   # proxy_url -> engine attribute for that rung's fake session (absent: no attribute)
        self.clock_now = NOW
        self.ahead = ReadAhead()
        self.proxy = ProxyRung(url=PROXY, refusal=lambda: self.refusal, tally=self.tally, slot=1, source="app",
                               exit_countries=("US",))
        self.ladder = self.make()

    def make(self, **kw):
        options = {"session_factory": self.session, "classify": classify, "proxy": self.proxy,
                   "read_ahead": self.ahead, "now": lambda: self.clock_now, **kw}
        return Ladder(self.store, **options)

    def session(self, proxy_url, countries):
        self.factory_args.append((proxy_url, countries))
        fake = FakeSession(proxy_url, self.script, self.opened, self.low_memory, self.exits)
        if proxy_url in self.engines:
            fake.engine = self.engines[proxy_url]
        return fake

    def play(self, *pages):
        self.script[:] = list(pages)

    def fetch(self, url="https://example.org/a/", *pages, **kw):
        if pages:
            self.play(*pages)
        return self.ladder.fetch(url, **kw)

    def blocked_pages(self, count, domain="example.org"):
        for i in range(count):
            self.fetch(f"https://{domain}/p{i}/", *[CHALLENGE] * 4)

    def route(self, domain="example.org"):
        return self.store.route(domain)

    def tries(self, domain="example.org"):
        rows = self.conn.execute("SELECT rung, outcome, exit_ip, exit_country FROM browser_tries WHERE domain = ? "
                                 "ORDER BY id", (domain,)).fetchall()
        return [tuple(row) for row in rows]

    def month_bytes(self):
        return self.tally.month_bytes("app")


@pytest.fixture
def env():
    return Env()


def test_home_pass_remembers_the_home_rung(env):
    read = env.fetch("https://example.org/a/", PASS, walked=True)
    assert read.passed and read.rung == "home" and env.opened == [None] and read.change == "passed"
    assert env.route().rung == "home" and env.route().limited_at is None
    assert [t[1] for t in env.tries()] == ["passed"]
    assert env.month_bytes() == 0   # the home address costs no proxy data
    assert env.factory_args == [(None, None)]


def test_proxy_tries_each_on_a_new_browser_with_exit_and_tally(env):
    read = env.fetch("https://example.org/a/", CHALLENGE, CHALLENGE, PASS, walked=True)
    assert read.passed and read.rung == "proxy" and env.opened == [None, PROXY]
    assert env.factory_args == [(None, None), (PROXY, ("US",))]
    logged = env.tries()
    assert [(t[0], t[1]) for t in logged] == [("home", "blocked"), ("proxy", "blocked"), ("proxy", "passed")]
    assert all(t[2] and t[3] == "US" for t in logged[1:]) and logged[0][2:] == (None, None)
    assert env.route().rung == "proxy"
    assert env.month_bytes() == 2 * (2_000_000 + 900)
    assert "secret99" not in json.dumps(read.tries)


def test_the_proxy_rung_restarts_the_browser_between_tries_up_to_the_policy(env):
    sessions = []
    original = env.session

    def watching(proxy_url, countries):
        sessions.append(original(proxy_url, countries))
        return sessions[-1]
    env.ladder = env.make(session_factory=watching, policy=Policy(proxy_tries=2))
    read = env.fetch("https://example.org/a/", CHALLENGE, CHALLENGE, CHALLENGE)
    assert not read.passed and [t[1] for t in env.tries()] == ["blocked"] * 3   # one home try, two proxy tries
    assert [s.restarts for s in sessions] == [0, 1]


def test_start_at_the_proxy_rung_skips_home(env):
    env.fetch("https://example.org/a/", CHALLENGE, PASS, start="proxy")
    assert env.opened == [PROXY]


def test_exit_country_is_logged_per_proxied_try(env):
    env.exits = [("198.51.100.7", "US"), ("198.51.100.8", None)]
    read = env.fetch("https://example.org/a/", CHALLENGE, CHALLENGE, PASS)
    assert read.passed
    assert [(t[2], t[3]) for t in env.tries()[1:]] == [("198.51.100.7", "US"), ("198.51.100.8", None)]
    assert [t["exit_country"] for t in read.tries[1:]] == ["US", None]


def test_exit_outside_the_allowed_countries_is_not_a_try_but_its_bytes_are_tallied(env):
    env.exits = [ExitNotAllowed("3 launches exited outside US for example.org")]
    read = env.fetch("https://example.org/a/", CHALLENGE)
    assert not read.passed and env.opened == [None, PROXY]
    assert "proxy not tried" in read.error and "outside US" in read.error
    assert [(t[0], t[1]) for t in env.tries()] == [("home", "blocked")]
    assert env.month_bytes() == 900


def test_not_found_ends_the_ladder_and_changes_no_route(env):
    read = env.fetch("https://example.org/x/", (False, 404, "Not found", "gone"))
    assert read.outcome == "not_found" and env.opened == [None]
    assert env.route() is None and read.change is None


def test_low_memory_is_not_tried_and_not_kept(env):
    env.low_memory = LowMemory("low memory: 900 MB available, 2300 MB needed")
    with env.ahead.reading() as kept:
        read = env.fetch("https://example.org/x/", PASS)
    assert read.low_memory and "low memory" in read.error and kept == []
    assert env.tries() == [] and env.route() is None


def test_a_busy_browser_is_not_tried(env):
    env.low_memory = BrowserBusy("browser busy (other)")
    read = env.fetch("https://example.org/x/", PASS)
    assert "browser busy" in read.error and not read.tries and env.route() is None


def test_a_launch_failure_walks_on_to_the_next_rung(env):
    def broken_then_fine(proxy_url, countries):
        if proxy_url is None:
            raise RuntimeError("no browser")
        return env.session(proxy_url, countries)
    env.ladder = env.make(session_factory=broken_then_fine)
    read = env.fetch("https://example.org/x/", PASS)
    assert read.passed and read.rung == "proxy"


def test_fetch_never_raises(env):
    def explode(proxy_url, countries):
        raise ValueError(f"boom {PROXY}")
    env.ladder = env.make(session_factory=explode)
    read = env.fetch("https://example.org/x/")
    assert not read.passed and "secret99" not in read.error


def test_a_refused_proxy_skips_the_proxy_rung(env):
    env.refusal = "proxy past this month's cap"
    read = env.fetch("https://example.org/x/", CHALLENGE)
    assert env.opened == [None] and not read.passed and "past this month's cap" in read.error


def test_no_proxy_rung_configured_or_no_url(env):
    env.ladder = env.make(proxy=None)
    assert "no proxy rung" in env.fetch("https://example.org/x/", CHALLENGE).error
    env.ladder = env.make(proxy=ProxyRung(url=lambda: None))
    assert "no proxy URL" in env.fetch("https://example.org/y/", CHALLENGE).error


def test_the_proxy_url_can_be_a_function_resolved_at_each_fetch(env):
    urls = iter(["http://one:pass1234@h:1", "http://two:pass5678@h:1"])
    env.ladder = env.make(proxy=ProxyRung(url=lambda: next(urls)))
    env.fetch("https://example.org/x/", CHALLENGE, PASS)
    env.fetch("https://example.org/y/", CHALLENGE, PASS)
    assert env.opened == [None, "http://one:pass1234@h:1", None, "http://two:pass5678@h:1"]


def test_five_blocked_pages_relimit_for_seven_days(env):
    env.blocked_pages(4)
    assert not env.route().limited_at
    env.blocked_pages(1)
    found = env.route()
    assert found.limited_at and found.retry_step == 1
    assert found.retry_at - found.limited_at == timedelta(days=7)
    assert env.ladder.limited("example.org", env.clock_now)
    assert env.ladder.start_rung("https://example.org/y/") is None
    assert list(env.ladder.relimited()) == ["example.org"]


def test_a_blocked_page_that_relimits_says_so(env):
    env.blocked_pages(4)
    read = env.fetch("https://example.org/last/", *[CHALLENGE] * 4)
    assert read.change == "relimited" and "limited again" in read.error


def test_errors_and_thin_pages_do_not_count_toward_the_streak(env):
    env.blocked_pages(4)
    env.fetch("https://example.org/thin/", *[(False, 200, "t", "short")] * 4)
    assert not env.route().limited_at


def test_not_found_pages_do_not_count_toward_the_streak(env):
    env.blocked_pages(4)
    env.fetch("https://example.org/gone/", (False, 404, "Not found", "gone"))
    env.blocked_pages(1)
    assert env.route().limited_at   # the missing page was left out: the fifth blocked page makes five in a row


def test_a_pass_breaks_the_streak(env):
    env.blocked_pages(4)
    env.fetch("https://example.org/ok/", PASS)
    env.blocked_pages(4)
    assert not env.route().limited_at


def test_the_guard_keeps_a_domain_that_mostly_passes(env):
    for i in range(6):   # 6 passes in the window, then 20 blocked tries: 6 of 26 = 23%, above the 20% guard
        env.store.record_try(Try(fetch_id=f"old{i}", domain="example.org", url="https://example.org/a/", rung="proxy",
                                 outcome="passed"))
    env.blocked_pages(5)
    assert not env.route().limited_at


def test_the_guard_does_not_overrule_a_low_pass_rate(env):
    for i in range(2):   # 2 passes and the streak's 20 blocked tries: 2 of 22 = 9%, under the 20% guard
        env.store.record_try(Try(fetch_id=f"old{i}", domain="example.org", url="https://example.org/a/", rung="proxy",
                                 outcome="passed"))
    env.blocked_pages(5)
    assert env.route().limited_at
    assert env.ladder.pass_rate("example.org", datetime.now(UTC) + timedelta(days=31)) == (0, 0)   # outside the window


def test_retry_after_seven_days_then_fourteen_then_thirty_and_a_pass_lifts(env):
    env.blocked_pages(5)
    first = env.route()
    assert env.ladder.start_rung("https://example.org/y/", first.retry_at - timedelta(minutes=1)) is None
    env.clock_now = first.retry_at + timedelta(minutes=1)
    assert env.ladder.start_rung("https://example.org/y/", env.clock_now) == "home"
    env.blocked_pages(1)   # a failed retry: limited again at once, for 14 days
    second = env.route()
    assert second.retry_step == 2 and second.retry_at - second.limited_at == timedelta(days=14)
    env.clock_now = second.retry_at + timedelta(minutes=1)
    env.blocked_pages(1)
    third = env.route()
    assert third.retry_step == 3 and third.retry_at - third.limited_at == timedelta(days=30)
    env.clock_now = third.retry_at + timedelta(minutes=1)
    env.blocked_pages(1)
    fourth = env.route()
    assert fourth.retry_step == 4 and fourth.retry_at - fourth.limited_at == timedelta(days=30)   # the last repeats
    env.clock_now = fourth.retry_at + timedelta(minutes=1)
    env.fetch("https://example.org/ok/", PASS)
    found = env.route()
    assert found.limited_at is None and found.retry_step == 0 and found.rung == "home"
    assert env.ladder.relimited() == {}


def test_a_retry_that_fails_relimits_even_without_a_new_streak(env):
    env.blocked_pages(5)
    env.clock_now = env.route().retry_at + timedelta(days=1)
    read = env.fetch("https://example.org/retry/", *[CHALLENGE] * 4)
    assert read.change == "relimited" and env.route().retry_step == 2


def test_the_policy_changes_the_numbers(env):
    env.ladder = env.make(policy=Policy(streak=2, retry_days=(1, 2)))
    env.blocked_pages(2)
    found = env.route()
    assert found.retry_at - found.limited_at == timedelta(days=1)


def test_a_remembered_rung_is_used_until_the_rewalk(env):
    env.store.save_pass("example.org", "proxy", True, env.clock_now)
    assert env.ladder.start_rung("https://www.example.org/b/", env.clock_now) == "proxy"
    assert env.ladder.start_rung("https://example.org/b/", env.clock_now + timedelta(days=29)) == "proxy"
    assert env.ladder.start_rung("https://example.org/b/", env.clock_now + timedelta(days=31)) is None


def test_a_pass_without_a_full_walk_keeps_the_walk_date(env):
    env.store.save_pass("example.org", "proxy", True, NOW - timedelta(days=20))
    env.fetch("https://example.org/a/", PASS, start="home", walked=False)   # remembered rung passes again
    assert env.route().walked_at == NOW - timedelta(days=20)
    env.fetch("https://example.org/b/", PASS, walked=True)
    assert env.route().walked_at == NOW


def test_assume_browser_starts_an_unrouted_domain_at_home(env):
    wanted = lambda domain: domain == "example.org"   # noqa: E731
    assert env.ladder.start_rung("https://example.org/a/", NOW, assume_browser=wanted) == "home"
    assert env.ladder.start_rung("https://other.org/a/", NOW, assume_browser=wanted) is None
    env.fetch("https://example.org/a/", CHALLENGE, CHALLENGE, CHALLENGE, CHALLENGE)   # tried, nothing passed, no rung
    assert env.route().rung is None
    assert env.ladder.start_rung("https://example.org/a/", NOW, assume_browser=wanted) == "home"
    assert env.ladder.start_rung("https://example.org/a/", NOW) is None


def test_a_domain_tried_without_a_pass_is_remembered_once(env):
    env.fetch("https://example.org/a/", *[CHALLENGE] * 4)
    first = env.route()
    assert first.rung is None and first.limited_at is None
    env.fetch("https://example.org/b/", *[CHALLENGE] * 4)   # a second blocked page must not insert a second row
    assert env.conn.execute("SELECT COUNT(*) FROM browser_routes").fetchone()[0] == 1


def test_a_read_ahead_is_taken_once_without_a_browser(env):
    url = "https://example.org/a/"
    with env.ahead.reading() as kept:
        ahead = env.fetch(url, PASS, walked=True)
    assert kept == [ahead] and ahead.ahead and env.opened == [None]
    taken = env.fetch(url)   # an empty script: any browser would fail
    assert taken is ahead and env.opened == [None] and len(env.tries()) == 1
    again = env.fetch(url, PASS)
    assert again is not ahead and env.opened == [None, None]


def test_a_blocked_read_ahead_is_kept(env):
    url = "https://example.org/a/"
    with env.ahead.reading() as kept:
        env.fetch(url, CHALLENGE, CHALLENGE, CHALLENGE, start="proxy")
    assert kept[0].outcome == "blocked" and env.fetch(url) is kept[0]


def test_a_stale_read_ahead_or_one_without_the_extract_is_read_again(env):
    url = "https://example.org/results?q=a"
    with env.ahead.reading():
        env.fetch(url, PASS)
    read = env.fetch(url, PASS, extract=lambda session: ["link"])
    assert not read.ahead and read.extracted == ["link"]
    with env.ahead.reading():
        env.fetch(url, PASS)
    env.ahead.ttl_s = -1
    assert not env.fetch(url, PASS).ahead


def test_the_read_ahead_ttl_uses_its_clock():
    moment = [0.0]
    ahead = ReadAhead(ttl_s=10, clock=lambda: moment[0])
    kept = Read(url="u", outcome="passed")
    with ahead.reading():
        ahead.keep(kept)
        assert ahead.take("u") is None   # the prefetch's own thread reads afresh
    moment[0] = 5
    assert ahead.take("u") is kept and ahead.take("u") is None
    with ahead.reading():
        ahead.keep(kept)
    moment[0] = 20
    assert ahead.take("u") is None
    with ahead.reading():
        ahead.keep(kept)
    ahead.clear()
    assert ahead.take("u") is None


def test_a_ladder_without_read_ahead_just_reads(env):
    env.ladder = env.make(read_ahead=None)
    assert env.fetch("https://example.org/a/", PASS).passed


def test_the_extract_runs_on_a_passed_page(env):
    read = env.fetch("https://example.org/a/", PASS, extract=lambda session: session.page.title())
    assert read.extracted == "A page" and read.title == "A page"


def test_a_blocked_try_keeps_the_page_title_in_its_detail(env):
    read = env.fetch("https://example.org/a/", *[CHALLENGE] * 4)
    assert "title 'Just a moment...'" in read.tries[0]["detail"] and "HTTP 403" in read.tries[0]["detail"]


def test_a_custom_domain_function_and_document_reader(env):
    seen = []
    env.ladder = env.make(domain_of=lambda url: "all", document=lambda session: seen.append(1) or ("T", PAGE, PAGE))
    read = env.fetch("https://example.org/a/", (False, 200, "ignored", "ignored"))
    assert read.title == "T" and seen and env.route("all").rung == "home"


def test_defaults_for_domain_and_document():
    assert default_domain_of("https://WWW.Example.org:8080/a") == "example.org"
    assert default_domain_of("not a url") == ""
    session = SimpleNamespace(page=SimpleNamespace(title=lambda: "t", inner_text=lambda s: "x", content=lambda: "<x>"))
    assert default_document(session) == ("t", "x", "<x>")


def test_the_store_schema_is_repeatable_and_table_names_are_checked(env):
    env.conn.executescript(env.store.schema())   # IF NOT EXISTS: running it again is harmless
    with pytest.raises(ValueError):
        SqliteRouteStore(lambda: None, routes="x; DROP TABLE y")
    custom = SqliteRouteStore(lambda: None, routes="r", tries="t")
    assert "CREATE TABLE IF NOT EXISTS r " in custom.schema() and "idx_t_domain" in custom.schema()


def test_the_tries_table_has_an_engine_column_checked_against_engines(env):
    columns = {row[1]: row for row in env.conn.execute("PRAGMA table_info(browser_tries)")}
    assert "engine" in columns and columns["engine"][3] == 0 and columns["engine"][4] is None   # nullable, no default
    assert "engine IN ('camoufox', 'invisible', 'seleniumbase')" in env.store.schema()
    env.conn.executescript(env.store.schema())   # still repeatable
    insert = "INSERT INTO browser_tries (domain, url, fetch_id, rung, outcome, engine) VALUES ('d', 'u', 'f', 'home', 'passed', ?)"
    env.conn.execute(insert, ("invisible",))
    env.conn.execute(insert, ("seleniumbase",))
    with pytest.raises(sqlite3.IntegrityError):
        env.conn.execute(insert, ("other",))


def engines_written(env):
    return [row[0] for row in env.conn.execute("SELECT engine FROM browser_tries ORDER BY id")]


def test_each_try_records_its_session_engine_and_read_tries_carry_it(env):
    env.engines = {None: "invisible", PROXY: "camoufox"}
    read = env.fetch("https://example.org/e/", CHALLENGE, PASS)
    assert read.passed and read.rung == "proxy"
    assert engines_written(env) == ["invisible", "camoufox"]
    assert [t["engine"] for t in read.tries] == ["invisible", "camoufox"]


def test_a_session_with_no_engine_or_an_unknown_one_records_null(env):
    read = env.fetch("https://example.org/n/", PASS)   # FakeSession has no engine attribute
    assert engines_written(env) == [None] and read.tries[0]["engine"] is None
    env.engines = {None: "other"}
    read = env.fetch("https://example.org/o/", PASS)
    assert engines_written(env) == [None, None] and read.tries[0]["engine"] is None


def tries_table_from_2_1_0(env):
    env.conn.executescript("DROP TABLE browser_tries; " + env.store.schema().replace(
        ",\n  engine    TEXT CHECK (engine IN ('camoufox', 'invisible', 'seleniumbase'))", ""))


def test_a_tries_table_from_2_1_0_keeps_the_page_and_does_not_walk_on(env, caplog):
    tries_table_from_2_1_0(env)
    assert "engine" not in {row[1] for row in env.conn.execute("PRAGMA table_info(browser_tries)")}
    with caplog.at_level("WARNING", logger="browser_lease"):
        read = env.fetch("https://example.org/old/", PASS, PASS)
    assert read.passed and read.rung == "home" and env.opened == [None]   # the proxy rung is not tried
    assert "try not recorded (OperationalError" in read.error and len(read.tries) == 1
    assert "https://example.org/old/: try not recorded (OperationalError" in caplog.text   # logged: callers may drop it


def test_an_unrecorded_try_keeps_its_own_outcome_in_the_error(env):
    tries_table_from_2_1_0(env)
    read = env.fetch("https://example.org/gone/", CHALLENGE, CHALLENGE, CHALLENGE, CHALLENGE)
    assert not read.passed and read.outcome == "blocked" and len(read.tries) == 4
    assert "proxy try 4: blocked" in read.error and read.error.endswith(")") and "try not recorded" in read.error


def test_a_store_with_custom_table_names_works(env):
    conn = sqlite3.connect(":memory:")

    @contextmanager
    def connect():
        yield conn
    store = SqliteRouteStore(connect, routes="my_routes", tries="my_tries")
    conn.executescript(store.schema())
    ladder = Ladder(store, session_factory=env.session, classify=classify, now=lambda: NOW)
    env.play(PASS)
    assert ladder.fetch("https://example.org/a/").passed
    assert store.route("example.org").rung == "home"
    assert conn.execute("SELECT COUNT(*) FROM my_tries").fetchone()[0] == 1
