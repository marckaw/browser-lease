"""One browser per host (Camoufox, invisible-playwright or SeleniumBase), shared by priority, with an escalation ladder for
refused pages."""
from . import proxy
from .ladder import (
    HOME,
    OUTCOME_ORDER,
    OUTCOMES,
    PROXY,
    Ladder,
    Policy,
    ProxyRung,
    Read,
    ReadAhead,
    Route,
    RouteStore,
    SqliteRouteStore,
    Try,
)
from .proxy import UsageTally
from .session import (
    ENGINES,
    MAX_RANK,
    BrowserBusy,
    BrowserSession,
    ExitNotAllowed,
    HostLock,
    LowMemory,
    PageDeadline,
    launch_camoufox,
    launch_invisible,
    launch_seleniumbase,
    mem_available_mb,
    read_holder,
)

__version__ = "2.4.1"

__all__ = [
    "ENGINES",
    "HOME",
    "MAX_RANK",
    "OUTCOMES",
    "OUTCOME_ORDER",
    "PROXY",
    "BrowserBusy",
    "BrowserSession",
    "ExitNotAllowed",
    "HostLock",
    "Ladder",
    "LowMemory",
    "PageDeadline",
    "Policy",
    "ProxyRung",
    "Read",
    "ReadAhead",
    "Route",
    "RouteStore",
    "SqliteRouteStore",
    "Try",
    "UsageTally",
    "launch_camoufox",
    "launch_invisible",
    "launch_seleniumbase",
    "mem_available_mb",
    "proxy",
    "read_holder",
]
