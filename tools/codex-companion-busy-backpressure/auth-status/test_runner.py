"""Pure mocks for the owned synthetic test-session timeout guard."""
import importlib.util
import io
from pathlib import Path
import signal
import subprocess
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("owned_runner", Path(__file__).with_name("run-tests.py"))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
    def execute(self, waits, *, missing_group=False):
        events = []
        child = {"alive": True}

        class Proc:
            pid = 43210

            def wait(self, timeout):
                events.append(("wait", timeout))
                result = waits.pop(0)
                if isinstance(result, BaseException):
                    raise result
                return result

        proc = Proc()

        def killpg(pgid, sig):
            self.assertEqual(pgid, proc.pid)
            events.append(("signal", sig))
            if missing_group:
                raise ProcessLookupError()
            if sig == signal.SIGKILL:
                child["alive"] = False

        with patch.object(runner.os, "name", "posix"), \
             patch.object(runner.subprocess, "Popen", return_value=proc) as popen, \
             patch.object(runner.os, "killpg", side_effect=killpg), \
             patch.object(runner.time, "sleep", side_effect=lambda seconds: events.append(("grace", seconds))), \
             patch("sys.stdout", new_callable=io.StringIO) as stdout:
            result = runner.run_owned(["node", "owned-test.mjs"], {"SYNTHETIC": "1"}, 3)
        popen.assert_called_once_with(["node", "owned-test.mjs"], env={"SYNTHETIC": "1"}, start_new_session=True)
        return result, events, child, stdout.getvalue()

    def test_success_never_signals_or_waits_for_cleanup(self):
        result, events, _, text = self.execute([0])
        self.assertEqual(result, 0)
        self.assertEqual(events, [("wait", 3)])
        self.assertEqual(text, "")

    def test_test_failure_is_preserved_without_signals(self):
        result, events, _, _ = self.execute([7])
        self.assertEqual(result, 7)
        self.assertEqual(events, [("wait", 3)])

    def test_timeout_kills_remaining_children_before_reaping_leader(self):
        result, events, child, _ = self.execute([subprocess.TimeoutExpired("owned", 3), 0])
        self.assertEqual(result, 124)
        self.assertFalse(child["alive"], "a child ignoring TERM must receive group KILL")
        self.assertEqual(events, [("wait", 3), ("signal", signal.SIGTERM),
                                  ("grace", 0.25), ("signal", signal.SIGKILL), ("wait", 2)])

    def test_disappeared_group_is_not_replaced_or_retargeted(self):
        result, events, _, _ = self.execute([subprocess.TimeoutExpired("owned", 3), 0], missing_group=True)
        self.assertEqual(result, 124)
        self.assertEqual([event for event in events if event[0] == "signal"],
                         [("signal", signal.SIGTERM), ("signal", signal.SIGKILL)])

    def test_unconfirmed_cleanup_stays_failure_with_bounded_wait(self):
        result, events, _, text = self.execute([
            subprocess.TimeoutExpired("owned", 3), subprocess.TimeoutExpired("owned", 2)
        ])
        self.assertEqual(result, 124)
        self.assertEqual(events[-1], ("wait", 2))
        self.assertIn("cleanup unconfirmed", text)

    def test_unsupported_platform_does_not_spawn(self):
        with patch.object(runner.os, "name", "nt"), patch.object(runner.subprocess, "Popen") as popen:
            with self.assertRaises(RuntimeError):
                runner.run_owned(["node", "owned-test.mjs"], {}, 3)
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
