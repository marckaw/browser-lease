"""One headless Camoufox per host, shared by priority, with an escalation ladder for refused pages."""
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
    MAX_RANK,
    BrowserBusy,
    BrowserSession,
    ExitNotAllowed,
    HostLock,
    LowMemory,
    launch_camoufox,
    mem_available_mb,
    read_holder,
)

__version__ = "2.0.1"

__all__ = [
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
    "mem_available_mb",
    "proxy",
    "read_holder",
]
