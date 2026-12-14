"""The Xvfb display. No display: fakes stand in."""
import os
import unittest
import unittest.mock

from browser_lease import chrome


class FakeProc:
    def __init__(self, exits=False):
        self.exits, self.calls = exits, []
        self.returncode = 1 if exits else None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")
        self.returncode = -15

    def kill(self):
        self.calls.append("kill")
        self.returncode = -9

    def wait(self, timeout=None):
        self.calls.append("wait")


class XvfbTests(unittest.TestCase):
    def popen(self, procs):
        started = []

        def popen(cmd, **_):
            started.append(cmd)
            return procs[len(started) - 1] if len(started) <= len(procs) else FakeProc()
        popen.started = started
        return popen

    def make(self, procs=(), connect=lambda n: True, locked=(), base=99):
        popen = self.popen(list(procs))
        xvfb = chrome.Xvfb(base=base, popen=popen, connect=connect, lock_exists=lambda n: n in locked,
                           sleep=lambda s: None)
        return xvfb, popen.started

    def test_starts_the_display_with_its_flags(self):
        xvfb, started = self.make()
        self.assertEqual(xvfb.display, ":99")
        self.assertEqual(started, [["Xvfb", ":99", "-nolisten", "tcp", "-screen", "0", "1920x1080x24"]])
        self.assertNotIn("-displayfd", started[0])

    def test_skips_a_locked_number(self):
        xvfb, started = self.make(locked={99, 100})
        self.assertEqual(xvfb.display, ":101")
        self.assertEqual(len(started), 1)

    def test_moves_on_when_the_process_exits_early(self):
        xvfb, started = self.make(procs=[FakeProc(exits=True)], connect=lambda n: n == 100)
        self.assertEqual(xvfb.display, ":100")
        self.assertEqual([c[1] for c in started], [":99", ":100"])

    def test_raises_and_kills_when_never_ready(self):
        proc = FakeProc()
        ticks = iter(range(1000))
        popen = self.popen([proc])
        with self.assertRaises(RuntimeError) as raised:
            chrome.Xvfb(base=99, popen=popen, connect=lambda n: False, lock_exists=lambda n: False,
                        sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertIn("not ready", str(raised.exception))
        self.assertIn("terminate", proc.calls)

    def test_gives_up_after_twenty_numbers(self):
        popen = self.popen([FakeProc(exits=True) for _ in range(25)])
        with self.assertRaises(RuntimeError):
            chrome.Xvfb(base=99, popen=popen, connect=lambda n: False, lock_exists=lambda n: False,
                        sleep=lambda s: None)
        self.assertEqual(len(popen.started), chrome.DISPLAY_TRIES)

    def test_close_is_idempotent(self):
        proc = FakeProc()
        xvfb, _ = self.make(procs=[proc])
        xvfb.close()
        xvfb.close()
        self.assertEqual(proc.calls.count("terminate"), 1)

    def test_close_kills_when_terminate_hangs(self):
        import subprocess
        proc = FakeProc()
        calls = {"n": 0}

        def wait(timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired("Xvfb", 5)
        proc.wait = wait
        xvfb, _ = self.make(procs=[proc])
        xvfb.close()
        self.assertTrue(proc.returncode == -9)

    def test_missing_binary_gives_the_apt_hint(self):
        def popen(cmd, **_):
            raise FileNotFoundError("Xvfb")
        with self.assertRaises(RuntimeError) as raised:
            chrome.Xvfb(base=99, popen=popen, connect=lambda n: True, lock_exists=lambda n: False)
        self.assertEqual(str(raised.exception), "engine 'seleniumbase' needs Xvfb (apt install xvfb)")

    def test_base_from_env(self):
        with unittest.mock.patch.dict(os.environ, {chrome.DISPLAY_ENV: "150"}):
            popen = self.popen([])
            xvfb = chrome.Xvfb(popen=popen, connect=lambda n: True, lock_exists=lambda n: False)
        self.assertEqual(xvfb.display, ":150")


if __name__ == "__main__":
    unittest.main()
