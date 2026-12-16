# Changelog

## v2.4.1 - 2026-12-16

- Same code as v2.4.0, which was tagged but never reached PyPI: its release workflow failed on a lint finding in a
  test. That test line is fixed. The changes are listed under v2.4.0.

## v2.4.0 - 2026-12-16

- **Page deadline** (engine `seleniumbase`). Each `get()` runs under a wall-clock watchdog, so a hung CDP call (seen in
  `solve_captcha()`, holding the host lock for up to an hour) no longer holds the host for ever. Past the limit the
  watchdog cancels SeleniumBase's pending tasks, kills Chrome at once and logs the browser thread's stack at warning
  level; `get()` shuts the browser and raises the new `PageDeadline`, the session still holding the lock (the next
  `get()` launches again). The kill spares any process started after the deadline fired, so it never hits a Chrome
  relaunched on the same `user_data_dir`. The limit comes from the session's own waits (`BrowserSession.page_limit_s()`:
  navigation, challenge waits with `SOLVE_ALLOWANCE_S` = 30 s per solve, load wait, `settle_s`, blank re-reads; times
  `DEADLINE_FACTOR` 1.25, plus `DEADLINE_MARGIN_S` 60 s), for example 1,054 s with `challenge_wait_s=45`; no new
  setting, and `page_deadline_s=` replaces it. Not armed without a driver (other engines, or a launcher returning two
  values). `counts()` gains `deadlines`.
- **`BrowserSession.deadline(seconds)`**: a context manager that bounds a client's own reads of `session.page` the same
  way (`PageDeadline: read over <seconds> s: <host>`). The exit-country trace reads run under it (`EXIT_READ_LIMIT_S`,
  120 s), and the ladder wraps its `document` and `extract` reads in it (`READ_LIMIT_S`, 60 s); a `PageDeadline` from
  any of them is an `error` try (even one from `extract` after the page passed: the read keeps no title, text or
  extract), and a home-rung deadline goes on to the proxy rung.
- **Logs**: each solve logs `challenge solve for <host> took <s> s`, and the solver's per-request line gains
  `met_challenge=0|1` (the browser found a challenge page at any point, cleared or not):
  `solve host=<host> outcome=<...> met_challenge=<0|1> <s>s`. `BrowserSession.met_challenge` holds it for the last `get`.

## v2.3.0 - 2026-12-13

- **Engine `seleniumbase`** (SeleniumBase Pure CDP Mode, Playwright attached over CDP; `pip install
  "browser-lease[seleniumbase]"`). Launches Playwright's Chromium (`playwright install chromium`) headed on its own Xvfb
  display, sandbox off, and solves a Cloudflare challenge ("Just a moment") with `solve_captcha()`, at most twice per
  wait. `BrowserSession.get` navigates with Playwright and waits for the `load` event (up to 30 s) before reading.
- **Proxy relay** (`proxy.Relay`): a proxied `seleniumbase` launch chains through a relay on `127.0.0.1` that adds the
  credentials, so none reaches a command line or a file; `bytes` is the relay's count both ways.
- **Launchers**: a launcher may return `(close, page, driver)`. A two-value launcher gets no solving and no relay byte
  count under any engine.
- **Tries table**: the engine CHECK gains `'seleniumbase'`. SQLite cannot alter a CHECK, so rebuild an existing table:
  create the new one from `SqliteRouteStore.schema()` under a new name, copy the rows, drop the old table, rename the
  new one and recreate its indexes, in one transaction.

## v2.2.2 - 2026-12-08

- Solver: an empty `proxy` is no proxy. `POST /v1` treats an empty `proxy` (`{}`, `""`, `[]`, `false`) or an object with no `url` as no proxy, as FlareSolverr does with `{}`. Prowlarr sends `"proxy": {}` with every request, which 2.2.1 refused with a 500. A proxy that names a `url` is still refused.
- Solver: refusals are logged. Each refused request logs a warning `refused host=<host> reason=<reason>` (`-` when the body has no usable URL; never the path or query string; control characters escaped). Before, a refusal answered 500 with no log line.

## v2.2.1 - 2026-12-08

- Blank documents: the title no longer counts (behavior change). A document with no visible body text is blank whatever its title, so a titled `<head>` with no `<body>` yet is re-read and, if it stays empty, returned with `blank=True` and `status_code` 502 instead of passing. A titled challenge page with no text is still a challenge and is waited out. A page whose only content is images or a canvas, with no text at all, now reads as blank too: set `blank_check=False` for such a site.

## v2.2.0 - 2026-12-08

Needs one schema change for `SqliteRouteStore` users.

- Engine per try (schema change): `Try.engine`, filled by the `Ladder` from the session's `engine`; `read.tries` entries carry it. `SqliteRouteStore` writes it to a new `engine` column, so an existing tries table needs, before upgrading: `ALTER TABLE browser_tries ADD COLUMN engine TEXT CHECK (engine IN ('camoufox', 'invisible'));` (use your table name). New tables from `schema()` have it. Older rows stay NULL unless you backfill them. A session that names no engine, or one outside `ENGINES`, records NULL.
- A failed `record_try` no longer walks the ladder on: the `Ladder` catches any store write failure. The try keeps its outcome, `read.passed` is unchanged, no further rung is tried for it, `read.error` gains `try not recorded (<error>)`, and the `browser_lease` logger warns with the page's URL. Before, the error was read as a browser failure and the next rung re-loaded the page.

## v2.1.0 - 2026-12-08

Additive, except one launch check.

- Unreadable memory refuses a launch (behavior change): with `min_mem_mb` set, a launch whose MemAvailable cannot be read now raises `LowMemory`; it used to launch unchecked.
- Engine choice: `BrowserSession(engine="invisible")` runs invisible-playwright instead of Camoufox (`pip install browser-lease[invisible]`, exact pin). Its engine pings a launch counter on GitHub at every launch, which no setting stops. It needs a sticky proxy exit; with `count_bytes=True`, `bytes` stays 0.
- DDoS-Guard: its interstitial counts as a challenge (waited out, then 403 with `challenged=True`); a manual-check page is reported at once.
- Solver server: `browser-lease-solver`, a FlareSolverr v1 compatible `request.get` server on one `BrowserSession` under the host lock.
- Blank documents: `get()` no longer reports a document with no title and no visible text as a pass. It re-reads up to `blank_retries` (3) times, then returns `blank=True` with status 502. `blank_check=False` keeps the old behavior.

## v2.0.1 - 2026-12-07

First public release: browser-lease 2.0.0 code, with a responsible-use section in the README and project links.
