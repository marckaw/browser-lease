# browser-lease

One browser per host ([Camoufox](https://camoufox.com), invisible-playwright or [SeleniumBase](https://seleniumbase.io)),
shared between processes by priority.

Several scripts, services or scheduled jobs on one machine often need a real browser, and a browser costs memory
(about 1.7 GB open). `browser-lease` makes them take turns. Each client asks for the host's one browser, and a
higher-ranked client that arrives while a lower-ranked one is working takes it over: the holder closes its browser
before its next page, waits, reopens and carries on from that page. Nothing in flight is lost, and a crashed holder
never leaves a stale lock.

On top of the lock the session adds Cloudflare-challenge waiting, an optional proxy with an exit-country check and a
monthly usage tally. An escalation ladder walks a refused page through the browser and proxy rungs and remembers, per
domain, which rung works.

Requires Python 3.12 or newer on Linux or macOS (the lock uses `flock`). The core has no dependencies.

```
pip install browser-lease                 # lock, session logic, ladder, proxy helpers
pip install "browser-lease[camoufox]"     # to launch Camoufox (adds camoufox[geoip])
pip install "browser-lease[invisible]"    # to launch invisible-playwright (engine="invisible"; exact pin)
pip install "browser-lease[seleniumbase]" # to launch SeleniumBase (engine="seleniumbase"; exact pin; needs Xvfb)
pip install "browser-lease[requests]"     # if you use requests_proxies() with requests
```

Camoufox downloads its browser on first use: run `python -m camoufox fetch` once. The `seleniumbase` engine needs `Xvfb`
(`apt install xvfb`) and Playwright's Chromium: run `playwright install chromium` once per Playwright version (see Engines).

## Host lock and priority sharing

```python
from browser_lease import BrowserSession

# A scheduled crawl: rank 1. A second client with priority=2 takes the browser from it between pages.
with BrowserSession("nightly-crawl", priority=1, wait_timeout_s=600, min_mem_mb=2200) as browser:
    for url in pages:
        reply = browser.get(url)     # yields to a higher rank first, if one waits; then loads the page
        print(reply.status_code, len(reply.text))
```

- One browser is open per host at a time. Every client runs as the same user, so the lock lives in that user's
  `~/.local/state/browser-lease/` (override: `directory=` or env `BROWSER_LEASE_DIR`). Clients of different users do
  not see each other.
- Ranks run from 0 to `MAX_RANK` (9). A client gives way to any client of a higher rank, never to a lower one.
  Equal ranks queue: whoever holds the browser keeps it until it is done.
- A waiting client raises a flag for its rank, and keeps it through any yield, so no lower rank slips in between.
- Locks are kernel `flock` locks. A killed process's locks vanish with it.
- `holder.json` in the lock directory names the current holder, for people reading the host. Nothing trusts it.
- `get()` returns a `requests`-like reply: `status_code` (403 while still challenged, 404 or 410 as the site
  answered, 502 for a blank document, else 200), `text`, `content`, `url`, `headers`, plus `challenged`, `blank` and
  `site_status` (the page's own document status, not a challenge's 403).
- Code that drives `browser.page` itself must call `browser.checkpoint()` before each page.
- Playwright's sync objects belong to the thread that made them: open, use and close a session in one thread.

Failures: `BrowserBusy` (the lock was not free within `wait_timeout_s`), `LowMemory` (less than `min_mem_mb`
available, or MemAvailable unreadable; checked after the lock is held), `ExitNotAllowed` and `PageDeadline` (see
below), and Camoufox's own launch errors. A failed `open()` or `checkpoint()` releases the lock; after `ExitNotAllowed`,
`PageDeadline` or a failed `restart()` the caller closes the session (or calls `get()` again, which launches again).

## Session features

- **Challenge waiting.** When a page is a challenge (Cloudflare, by title or by the challenge script in any language;
  or DDoS-Guard, by title) the session waits up to `challenge_wait_s` for the browser to solve it, reloads up to `challenge_retries` times, and
  reports 403 if it is still a challenge. A DDoS-Guard page that asks for a manual check ("could not verify your
  browser automatically") never clears by itself, so it is reported at once, after the reloads. A cleared challenge's page keeps its own status in `site_status`. The
  profile (`user_data_dir`) keeps cookies such as `cf_clearance` between runs.
- **Blank documents.** A document with no visible body text, whatever its title, is a read before the page's own load
  (a titled `<head>` with no `<body>` yet counts). The
  session waits for the load and reads again, up to `blank_retries` (3) times a second apart; if it is still blank,
  `get()` returns `blank=True` and `status_code` 502, never 200. A re-read that reaches a challenge waits it out like
  any challenge, and the reply takes the later document's status. A 404 or 410 is not checked. A titleless page with
  text (a `text/plain` reply, an IP echo) is not blank; nor is a thin page with a little text: check its text in
  `classify`. `blank_check=False` turns the check off.
- **Engines.** `engine="camoufox"` (default) or `engine="invisible"` ([invisible-playwright](https://pypi.org/project/invisible-playwright/);
  `pip install "browser-lease[invisible]"`, pinned to one version: a beta, single-maintainer package that downloads its
  engine on first use and pings a launch counter on GitHub at every launch, which no setting stops; the browser also
  makes Firefox's usual calls to Mozilla services, telemetry included).
  It always runs on a profile directory: `user_data_dir` if set, else a temporary one removed on close. A persistent
  profile also fixes the fingerprint seed across runs (the package stores it in the profile). On Linux its headless
  mode needs Xvfb (`apt install xvfb`); its engine cache is `~/.cache/invisible-playwright` (about 825 MB on disk).
  It needs a sticky proxy exit (a rotating proxy raises `ProxyEgressDrifted`, which counts as an error), so the proxy
  rung stays Camoufox. Its driver gives no request sizes: with `count_bytes=True`, `bytes` stays 0 and one warning is
  logged. `holder.json` names the engine. `launcher=` overrides an engine's launcher.
- **Engine `seleniumbase`** (`engine="seleniumbase"`; `pip install "browser-lease[seleniumbase]"`, pinned to one
  SeleniumBase version, tested with it). SeleniumBase's Pure CDP Mode launches Playwright's own Chromium (a Chrome for
  Testing build), headed on its own `Xvfb` display, sandbox off, and Playwright is attached over CDP, so
  `session.page` is an ordinary Playwright page. `get()` navigates with Playwright; on a Cloudflare challenge ("Just a
  moment") it calls SeleniumBase's `solve_captcha()` after 4 s, at most twice per wait. Not SeleniumBase's own `goto`:
  under a context-wide `page.context.route(...)` it stalls until its 60 s timeout (Playwright's route handlers cannot run
  while it holds the thread). `solve_captcha()` works with such a route.
  - *Which engine:* Camoufox is the default and the light one; `invisible` needs a sticky exit; `seleniumbase` passed
    21 of 21 pages from a home IP where invisible-playwright passed 15 (Base #22), and clears an interactive Cloudflare
    challenge, at a higher cost in memory.
  - *Memory* (7 pages, 3 rounds, the VM): Pss median 928 MB, max 1,024 MB; MemAvailable drop median 646 MB, max 715 MB.
  - *Chrome:* the client's Playwright names it (`chromium.executable_path`; `playwright install chromium` downloads it),
    so one Chrome serves Playwright's own reads and this engine, and a Playwright upgrade moves both.
    `launch_options={"binary_location": ...}` names another Chrome binary.
  - *Display:* each launch starts `Xvfb :<n>` (from `:99`, env `BROWSER_LEASE_DISPLAY_BASE`) and stops it on close.
  - *Proxy:* Chromium takes no credentials on its command line, so a proxied launch runs through a relay on `127.0.0.1`
    (`browser_lease.proxy.Relay`) that adds them; nothing holds them on disk or in a command line. Any local process can
    use the relay's open port while the browser runs. `bytes` is the relay's count of every byte to and from the
    proxy (what it can bill), not response sizes; one upstream connection per browser connection.
  - *Process-wide settings:* the launch briefly sets `sys.argv`, `DISPLAY` and `TMPDIR` (restored after), so no caller flag
    reaches SeleniumBase and Chrome's scratch folders land in the launch folder. Keep one thread per session.
  - *Leftovers:* `solve_captcha()` creates `./downloaded_files/pyautogui.lock` (empty) in the working directory. A
    process killed before `close()` (SIGKILL, or SIGTERM without a handler) leaves its launch folder
    `$TMPDIR/browser-lease-sb-*` (about 27 MB, profile and Chrome's scratch).
- **Browser defaults.** Camoufox starts headless, with `humanize` cursor movement and a Windows fingerprint. Override
  any Camoufox option with `launch_options={...}`.
- **Optional proxy.** Pass `proxy_url=` and the browser also gets `geoip=True` (time zone and locale of the exit) and
  `locale="en-US"` (Camoufox otherwise draws the language at random from the exit country). `restart()` opens a new
  browser without giving up the lock, which gives a new exit IP on a rotating proxy.
- **Exit-country check.** With `proxy_url` and `exit_countries=("US",)`, `get()` reads the page host's own
  `https://<host>/cdn-cgi/trace` in the browser before the first page of that host in each launch, and relaunches
  when the exit is outside the list, up to `exit_tries` launches, then raises `ExitNotAllowed` with no page loaded.
  On a rotating proxy the exit differs per destination host, which is why the page's own host is read. A host with no
  trace (not Cloudflare-fronted, or a network error) counts as unknown and its page loads. `session.exit_ip` and
  `session.exit_country` hold the last reading.
- **Page deadline** (engine `seleniumbase`). No page read can hold the host lock for ever. Each `get()` runs under a
  wall-clock watchdog; past its limit the browser is killed and shut, `get()` raises `PageDeadline`, and the session
  keeps the host lock (the next `get()` launches again; `close()` releases it). `counts()["deadlines"]` counts them,
  `errors` too. Why: a hung CDP call (seen in `solve_captcha()` on a challenge page) waits for an answer that never
  comes, and every client on the host waits behind it. The limit comes from the session's own waits, sized so that a
  slow page that would have finished is not cut: what the sum leaves out (the reads' retries while a page navigates,
  each poll's own read time) is covered by the factor and the margin, not counted. `session.page_limit_s()` reports
  it (seconds, after `open()`):

  - `nav` = 60 (the navigation timeout); `wait` = `4 + 2 * (30 + challenge_wait_s)` (a challenge wait with its two
    solves, each allowed 30 s); `ready` = 30; `blank` = `blank_retries * (nav + 1)` when `blank_check`, else 0.
  - `sum` = `nav + wait + challenge_retries * (nav + wait) + ready + settle_s + blank + wait`.
  - limit = `ceil(1.25 * sum + 60)`. With `challenge_wait_s=45`, one reload, no settle and 3 blank re-reads: 1,054 s;
    with `challenge_wait_s=20`, no reload, `settle_s=4`: 667 s.

  Bounded: `get()`, each exit-country trace read (120 s), and any read a client wraps in `with session.deadline(seconds):`
  (the ladder wraps its `document` and `extract` reads in `deadline(READ_LIMIT_S)`, 60 s; `deadline()` raises
  `PageDeadline` with `read over <seconds> s: <host>`, and `RuntimeError` when entered inside another). Not bounded:
  lock waits, launches, `close()`, engines other than `seleniumbase` (or a launcher that returns no driver), and a
  client's own reads outside `deadline()`. A client sees `PageDeadline` like any error: the ladder records an `error`
  try (detail `PageDeadline: ...`) and, on the home rung, goes on to the proxy rung. The log names the blocked call:
  at warning level, the browser thread's stack when the deadline fired. `page_deadline_s=` replaces the limit (tests).
- **Usage tally.** With `count_bytes=True`, `session.bytes` adds up every response's headers and body: the network
  cost of a proxied page. `UsageTally` keeps a monthly count of requests, bytes and throttled answers per slot, source
  and kind, wherever you store it:

```python
from browser_lease import UsageTally

def update(key, change):          # must atomically replace the text stored under key with change(old_text)
    ...
def load(key):                    # the text, or None
    ...

tally = UsageTally(update, load)  # tz=ZoneInfo("UTC") to start months in another zone; default: the system's zone
tally.record(slot=1, source="crawler", kind="page", nbytes=session.bytes)
tally.month_bytes("crawler")      # this month's total, for a cap
```

- **Proxy helpers** (`browser_lease.proxy`): `proxy_url(slot)` reads the URL for slot 1 or 2 from env
  `BROWSER_LEASE_PROXY_URL_<slot>` or the file `proxy_url_<slot>.txt` in `~/.config/browser-lease/` (override:
  `directory=` or env `BROWSER_LEASE_PROXY_DIR`; keep the file mode 600); `mask(text)` removes credentials from any
  message that could hold a proxy URL; `playwright_proxy(url)` and `requests_proxies(url)` give the URL in each
  client's form.

## Escalation ladder

For pages a plain fetch is turned away from. The ladder tries rung `home` (Camoufox from the host's own address),
then rung `proxy` (Camoufox through your proxy, up to `Policy.proxy_tries` tries, each on a new browser). It starts
where `start_rung` says, so what you try first (plain HTTP, another browser) stays yours.

- **Route memory.** Each domain's working rung is remembered and used directly; a remembered rung that fails walks
  on down the ladder; the whole ladder is walked again after `rewalk_days` (30).
- **Re-limit.** A page counts as blocked when every counted try was blocked (your `classify` decides). A not-found, a
  thin page, a network error and a low-memory refusal never count. `streak` (5) blocked pages in a row re-limit the
  domain, unless its pass rate over `guard_days` (30) is at least `guard_pass_rate` (0.2) with `guard_min_tries` (10)
  or more counted tries. A re-limited domain is retried on the first page wanted after 7 days, then 14, then 30
  (`retry_days`); a pass lifts the limit.
- **Not tried.** Low memory, a busy browser, a proxy your `refusal()` declines (a switch, a monthly cap) or
  `ExitNotAllowed`. The page stays refused for you to try again later.
- **Read ahead.** `ReadAhead` keeps the reads a batch makes on a background thread, so the next `fetch` of the same
  URL takes its read once instead of walking the ladder again.

```python
import sqlite3
from contextlib import contextmanager

from browser_lease import BrowserSession, Ladder, ProxyRung, SqliteRouteStore, proxy

@contextmanager
def connect():
    conn = sqlite3.connect("routes.db")
    try:
        yield conn
    finally:
        conn.close()

store = SqliteRouteStore(connect)
with connect() as conn:
    conn.executescript(store.schema())          # browser_routes and browser_tries

def make_session(proxy_url, exit_countries):    # proxy_url is None on the home rung
    return BrowserSession("crawler", priority=1, proxy_url=proxy_url, count_bytes=bool(proxy_url),
                          exit_countries=exit_countries, wait_timeout_s=600)

def classify(reply, title, text):               # one of: passed, blocked, not_found, thin, error
    if reply.challenged:
        return "blocked"
    if reply.blank:
        return "thin"
    if reply.site_status in (404, 410):
        return "not_found"
    return "passed" if len(text) > 500 else "thin"

ladder = Ladder(
    store, session_factory=make_session, classify=classify,
    proxy=ProxyRung(url=lambda: proxy.proxy_url(1), source="crawler", exit_countries=("US",)),
)

start = ladder.start_rung("https://example.org/page")   # None: try plain HTTP first
read = ladder.fetch("https://example.org/page", start=start or "home", walked=start is None)
print(read.outcome, read.rung, read.title)               # read.text and read.html hold the page
```

`fetch` never raises: failures come back as `read.error`. `read.tries` lists each try (rung, outcome, exit IP and
country, bytes, seconds, engine); `read.change` is `"passed"`, `"relimited"` or None.

Bring your own storage with the `RouteStore` protocol (`route`, `limited_routes`, `save_pass`, `save_tried`,
`save_relimit`, `record_try`, `page_outcomes`, `pass_rate`). `SqliteRouteStore(connect, routes="browser_routes",
tries="browser_tries")` takes other table names. Each try records its engine (`camoufox`, `invisible`, `seleniumbase` or NULL); a
tries table made before 2.2.0 needs `ALTER TABLE browser_tries ADD COLUMN engine TEXT CHECK (engine IN ('camoufox',
'invisible', 'seleniumbase'));` (use your table name) before `record_try` works. A table made before 2.3.0 rejects
`'seleniumbase'`: rebuild it (CHANGELOG 2.3.0).

## Configuration reference

`HostLock(client, *, priority=0, directory=None, poll_s=0.5)`

| Argument | Default | Meaning |
| --- | --- | --- |
| `client` | required | name of the asking client, written to `holder.json` and the log |
| `priority` | 0 | rank, 0 to `MAX_RANK` (9) |
| `directory` | env `BROWSER_LEASE_DIR`, else `~/.local/state/browser-lease/` | where the lock files live |
| `poll_s` | 0.5 | seconds between lock attempts |

`BrowserSession(client, *, ...)`

| Argument | Default | Meaning |
| --- | --- | --- |
| `engine` | `"camoufox"` | `"camoufox"`, `"invisible"` or `"seleniumbase"`; anything else raises `ValueError` |
| `priority` | 0 | the client's rank |
| `proxy_url` | None | full proxy URL; adds `geoip=True` and `locale="en-US"` |
| `user_data_dir` | None | persistent profile directory; None for a fresh profile each launch |
| `launch_options` | None | engine options, merged over the defaults (Camoufox: `headless=True, humanize=True, os="windows"`; invisible: `headless=True, show_cursor=False, preload_newtab=False`; seleniumbase: `binary_location`, plus `proxy_url` and `user_data_dir` when set; any other key goes to `sb_cdp.Chrome`, e.g. `lang`, `sandbox`, `tzone`) |
| `challenge_wait_s` | 30 | seconds to wait for a challenge to clear |
| `challenge_retries` | 1 | reloads after a challenge that did not clear |
| `blank_check` | True | re-read a document with no visible body text, then report it `blank` |
| `blank_retries` | 3 | re-reads of a blank document, a second apart |
| `settle_s` | 0 | seconds to wait after the load of an unblocked page |
| `wait_timeout_s` | None | seconds `open()` waits for the lock (None: no limit) |
| `resume_timeout_s` | None | the same after a yield (None: no limit) |
| `min_mem_mb` | None | refuse to launch below this MemAvailable (`LowMemory`) |
| `count_bytes` | False | add up response bytes in `session.bytes` |
| `on_yield` | None | `on_yield(session)` called after the browser is given up, before waiting |
| `exit_countries` | None | ISO codes the proxy exit may be in; used with `proxy_url` only |
| `exit_tries` | 3 | launches allowed before `ExitNotAllowed` |
| `page_deadline_s` | None | replaces `page_limit_s()`, the wall-clock limit of one `get()` (engine `seleniumbase`; tests) |
| `lock` | None | a `HostLock` to use instead of making one (tests) |
| `launcher` | the engine's (`launch_camoufox`, `launch_invisible`, `launch_seleniumbase`) | `launcher(options)` returning `(close, page)` or `(close, page, driver)` (tests, other browsers); a two-value launcher gets no challenge solving and no relay byte count, whatever the engine |
| `meminfo` | `/proc/meminfo` | where MemAvailable is read |

`Policy(rewalk_days=30, streak=5, guard_days=30, guard_min_tries=10, guard_pass_rate=0.2, retry_days=(7, 14, 30),
proxy_tries=3)`

`Ladder(store, *, session_factory, classify, document=None, policy=Policy(), domain_of=None, proxy=None,
read_ahead=None)`: `document(session)` returns `(title, text, html)` (default: read from `session.page`);
`domain_of(url)` names the route key (default: the host without `www.`).

`ProxyRung(url=None, refusal=None, tally=None, slot=1, source="ladder", exit_countries=None)`: `url` is a string or a
function returning one; `refusal()` returns why the rung is not tried now, or None; a proxied try's bytes go to
`tally` under `slot` and `source`.

`ReadAhead(ttl_s=7200)`.

| Environment variable | Meaning |
| --- | --- |
| `BROWSER_LEASE_DIR` | lock directory |
| `BROWSER_LEASE_PROXY_DIR` | directory of `proxy_url_<slot>.txt` files |
| `BROWSER_LEASE_PROXY_URL_<slot>` | proxy URL for slot 1 or 2; beats the file |

## Solver server

`browser-lease-solver` (or `python -m browser_lease.solver`) is a [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr)
v1 compatible HTTP server for `request.get`. It runs one `BrowserSession` under the host lock, so it shares the
browser with your other clients by priority. Standard library only; it needs the engine's package installed.

```
browser-lease-solver --engine invisible --priority 3 --profile ~/solver-profile --allow-domain example.org
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--host` | `127.0.0.1` | bind address |
| `--port` | `8191` | FlareSolverr's port |
| `--engine` | `invisible` | `camoufox`, `invisible` or `seleniumbase`; exits with the install hint when its package is missing |
| `--client` | `solver` | lock client name |
| `--priority` | `0` | lock rank, 0 to 9 |
| `--profile` | none | persistent profile directory: keeps clearance cookies, and (invisible) one fixed fingerprint |
| `--idle-s` | `60` | close the browser, and free the lock, after this long without a request |
| `--challenge-wait-s` | `45` | per load |
| `--min-mem-mb` | none | refuse to launch below this MemAvailable |
| `--allow-domain` | any | repeatable; refuse a host that is not one of these or a subdomain |

API:

- `GET /` answers `{"msg": "FlareSolverr is ready!", "version": ..., "userAgent": ""}`; `GET /health` answers
  `{"status": "ok"}`.
- `POST /v1` with JSON `{"cmd": "request.get", "url": ..., "maxTimeout": 60000}`. `maxTimeout` is in milliseconds
  (default 60000, at most 300000). Optional: `cookies` (a list of `{name, value, domain?, path?}` added before the
  load) and `returnOnlyCookies` (`solution.response` is then empty). `request.post`, `sessions.*` and a per-request
  `proxy` naming a `url` are refused (an empty `proxy` or one without `url` is no proxy); `session` and
  `session_ttl_minutes` are ignored. Each refusal logs a warning with the host and the reason.
- Success (HTTP 200): `{"status": "ok", "message": "", "solution": {"url", "status", "headers": {}, "response",
  "cookies", "userAgent"}, "startTimestamp", "endTimestamp", "version"}`. A page the site answered 404 or 410 is `ok`
  with that `solution.status`.
- Failure (HTTP 500): the same envelope with `"status": "error"`, a `message` and no `solution`: `challenge not
  solved`, `blank document`, `browser busy`, `Timeout`, or the refusal's reason.

One request runs at a time; others wait in a queue and fail with `Timeout` when their `maxTimeout` passes first. The
log has one line per request: host only, outcome, seconds. Between requests the open browser keeps the lock and
yields only before its next page, so a higher-ranked client waits up to `--idle-s`. On SIGTERM the request in hand
finishes and queued ones fail with `solver shutting down`.

**Bind to loopback or a private interface only, never a public one:** the server loads any URL a caller sends, so
use `--allow-domain`. From a Docker container, bind to the bridge gateway address and allow the container's subnet in
the host firewall.

## Responsible use

This library makes a browser work through the access controls some sites put up. Use it only where you have the right
to.

- Use it for public pages that turn away plain HTTP clients, at a human pace.
- Read only what you have the right to read. Do not use it for logins, paywalls, accounts or sites whose terms forbid
  automated access.
- Honor each site's `robots.txt` and terms of service.
- Keep the proxy rung off unless a page cannot be read without it. When you need it, use a provider whose exit
  addresses take part with consent.
- The ladder's 7-, 14- and 30-day back-off is by design. Do not tune it away to keep hitting a site that refuses you.
- The solver server is for your own clients on your own host.
- You are responsible for what you fetch.

## Development

```
uv sync
uv run pytest -q -m "not browser"
uv run ruff check .
```

Tests use a fake launcher and an in-memory SQLite database; none starts a browser. The `browser` marker is for tests
that need Camoufox installed. `tests/test_deadline_live.py` hangs a real SeleniumBase Chrome on a local page and checks
the page deadline; opt in with `BROWSER_LEASE_LIVE=1` (needs `pip install -e ".[seleniumbase]"`, Xvfb and Playwright's
Chromium; about 1 GB and 3 minutes).

## License

MIT. See `LICENSE`.
