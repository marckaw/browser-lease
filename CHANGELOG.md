# Changelog

## v2.1.0 - 2026-12-08

Additive, except one launch check.

- Unreadable memory refuses a launch (behavior change): with `min_mem_mb` set, a launch whose MemAvailable cannot be read now raises `LowMemory`; it used to launch unchecked.
- Engine choice: `BrowserSession(engine="invisible")` runs invisible-playwright instead of Camoufox (`pip install browser-lease[invisible]`, exact pin). Its engine pings a launch counter on GitHub at every launch, which no setting stops. It needs a sticky proxy exit; with `count_bytes=True`, `bytes` stays 0.
- DDoS-Guard: its interstitial counts as a challenge (waited out, then 403 with `challenged=True`); a manual-check page is reported at once.
- Solver server: `browser-lease-solver`, a FlareSolverr v1 compatible `request.get` server on one `BrowserSession` under the host lock.
- Blank documents: `get()` no longer reports a document with no title and no visible text as a pass. It re-reads up to `blank_retries` (3) times, then returns `blank=True` with status 502. `blank_check=False` keeps the old behavior.

## v2.0.1 - 2026-12-07

First public release: browser-lease 2.0.0 code, with a responsible-use section in the README and project links.
