"""The SeleniumBase engine's virtual display.

**Xvfb.** Each launch starts its own display (`Xvfb :<n>`, `-displayfd` fails on WSL: WSLg mounts `/tmp/.X11-unix`
read-only) and stops it on close. The browser is Playwright's Chromium (`playwright install chromium`), found by
`launch_seleniumbase`.
"""
from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

DISPLAY_ENV = "BROWSER_LEASE_DISPLAY_BASE"
BASE_DISPLAY = 99
DISPLAY_TRIES = 20
DISPLAY_SIZE = "1920x1080x24"
READY_TIMEOUT_S = 5.0
READY_POLL_S = 0.1


class Xvfb:
    """A virtual display on its own number. Started by `Xvfb()`, stopped by `close()` (idempotent). `display` is
    `":<n>"`. Tries numbers from `BASE_DISPLAY` (env `BROWSER_LEASE_DISPLAY_BASE`) upward, at most `DISPLAY_TRIES`;
    skips one whose `/tmp/.X<n>-lock` exists or whose server exits at once (taken). Not `-displayfd`: it fails on WSL.
    `popen`, `connect` and `lock_exists` are for tests."""

    def __init__(self, *, base: int | None = None, popen=subprocess.Popen, connect=None, lock_exists=None,
                 sleep=time.sleep, clock=time.monotonic):
        base = int(os.environ.get(DISPLAY_ENV, BASE_DISPLAY)) if base is None else base
        self._proc, self.display = None, None
        connect = connect or self._connect
        lock_exists = lock_exists or (lambda n: Path(f"/tmp/.X{n}-lock").exists())
        for number in range(base, base + DISPLAY_TRIES):
            if lock_exists(number):
                continue
            try:
                proc = popen(["Xvfb", f":{number}", "-nolisten", "tcp", "-screen", "0", DISPLAY_SIZE],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except FileNotFoundError as exc:
                raise RuntimeError("engine 'seleniumbase' needs Xvfb (apt install xvfb)") from exc
            state = self._wait(proc, number, connect, sleep, clock)
            if state == "ready":
                self._proc, self.display = proc, f":{number}"
                return
            if state == "timeout":
                self._stop(proc)
                raise RuntimeError(f"Xvfb :{number} not ready in {READY_TIMEOUT_S:.0f} s")
        raise RuntimeError(f"no free display from :{base} in {DISPLAY_TRIES} tries")

    @staticmethod
    def _connect(number: int) -> bool:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(f"\0/tmp/.X11-unix/X{number}")
            return True
        except OSError:
            return False
        finally:
            sock.close()

    @staticmethod
    def _wait(proc, number, connect, sleep, clock) -> str:
        """"ready", "taken" (the process exited first) or "timeout"."""
        deadline = clock() + READY_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                return "taken"
            if connect(number):
                return "ready"
            if clock() >= deadline:
                return "timeout"
            sleep(READY_POLL_S)

    @staticmethod
    def _stop(proc) -> None:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            self._stop(proc)

