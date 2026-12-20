"""Tests for root-scripts/ci-priority{,-rollback}.sh with a fake systemctl (no root, no host changes)."""
import os, pathlib, re, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RS = ROOT / "root-scripts"
RESTORE_AT_EPOCH = 1795003200  # 2026-11-18T12:00:00Z, the deadline in ci-priority.sh
BEFORE_DEADLINE = str(RESTORE_AT_EPOCH - 3600)  # tests run at a fixed time, not the real clock
G = 1024 * 1024 * 1024

CI_UNITS = (
    "system-hwci.slice",
    "github-runner-4.service",
    "github-runner-hollywool-ru.service",
)
FORBIDDEN_TOUCH = (
    "user.slice",
    "user-997.slice",
    "user@997.service",
    "orca-worker.service",
    "docker",
)
# unit -> initial properties as real `systemctl show` would report them
UNITS0 = {
    "system-hwci.slice": {"CPUWeight": "[not set]", "IOWeight": "[not set]"},
    "github-runner-4.service": {"CPUWeight": "100", "IOWeight": "[not set]"},
    "github-runner-hollywool-ru.service": {"CPUWeight": "[not set]", "IOWeight": "200"},
    # Untouchable site-priority / agent units present in the world:
    "user.slice": {"CPUWeight": "1000", "MemoryLow": str(8 * G)},
    "user-997.slice": {"MemoryLow": str(8 * G)},
    "user@997.service": {"MemoryLow": str(8 * G)},
    "orca-worker.service": {"CPUWeight": "100"},
}

CORRUPT_STATES = {
    "marker_with_tail": "weight system-hwci.slice unset\nio system-hwci.slice unset\ncomplete extra\ncomplete\n",
    "value_with_tail": "weight system-hwci.slice 100 junk\nio system-hwci.slice unset\ncomplete\n",
    "line_after_marker": "weight system-hwci.slice unset\ncomplete\nio system-hwci.slice unset\n",
    "blank_line": "weight system-hwci.slice unset\n\ncomplete\n",
    "two_markers": "weight system-hwci.slice unset\ncomplete\ncomplete\n",
    "unknown_unit": "weight user.slice 100\ncomplete\n",
    "unknown_io_unit": "io orca-worker.service 100\ncomplete\n",
    "bad_weight_value": "weight system-hwci.slice 800;rm\ncomplete\n",
    "bad_io_value": "io system-hwci.slice idle\ncomplete\n",
    "truncated_field": "io github-runner-4.service\ncomplete\n",
    "vertical_tab": "weight\x0bsystem-hwci.slice\x0b100\ncomplete\n",
    "nul_byte": "weight system-hwci.slice 1\x0000\ncomplete\n",
}

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
D="$FAKE_DIR"; echo "$*" >> "$D/calls.log"
case "$1" in
  show) p="$3"; u="$5"; [ "${FAKE_SHOW_FAIL:-}" = "$p:$u" ] && exit 1
     if [ "$p" = LoadState ]; then [ -f "$D/w/$u" ] && echo loaded || echo not-found; exit 0; fi
     grep -m1 "^${p}=" "$D/w/$u" 2>/dev/null | cut -d= -f2-; exit 0 ;;
  set-property) u="$3"; [ "${FAKE_SETPROP_FAIL:-}" = "$u" ] && exit 1
     shift 3
     for kv in "$@"; do k="${kv%%=*}"; v="${kv#*=}"
       [ -z "$v" ] && v="[not set]"   # как реальный systemd: пустое присваивание сбрасывает в [not set]
       touch "$D/w/$u"
       grep -v "^${k}=" "$D/w/$u" > "$D/w/$u.t" 2>/dev/null
       echo "${k}=${v}" >> "$D/w/$u.t"; mv "$D/w/$u.t" "$D/w/$u"
     done; exit 0 ;;
  enable) [ -n "${FAKE_ENABLE_FAIL:-}" ] && exit 1; [ "$2" = "--now" ] && touch "$D/active/$3"; exit 0 ;;
  disable) shift; [ "$1" = "--now" ] && shift; rm -f "$D/active/$1"; exit 0 ;;
  stop) rm -f "$D/active/$2"; exit 0 ;;
  start) touch "$D/active/$2"; exit 0 ;;
  is-active) [ "$2" = "-q" ] && shift; [ -n "${FAKE_ISACTIVE_FAIL:-}" ] && exit 1; [ -f "$D/active/$2" ] ;;
  daemon-reload) exit 0 ;;
esac
exit 0
"""


class T(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        for sub in ("active", "w", "units"):
            (self.d / sub).mkdir()
        for u, props in UNITS0.items():
            (self.d / "w" / u).write_text("".join(f"{k}={v}\n" for k, v in props.items()))
        sc = self.d / "systemctl"; sc.write_text(FAKE_SYSTEMCTL); sc.chmod(0o755)
        self.bin = self.d / "rs"; self.bin.mkdir()
        for name in ("ci-priority", "ci-priority-rollback"):
            src = (RS / f"{name}.sh").read_text()
            block = (f'HW_SYSTEMCTL="{sc}"\nHW_STATE_DIR="{self.d}/state"\nHW_UNIT_DIR="{self.d}/units"\n'
                     f'HW_LIBEXEC="{self.d}/libexec"\nHW_NOW="${{FAKE_NOW:-}}"\nHW_LOCK_WAIT=1\n')
            src = re.sub(r"(# BEGIN HW PATHS[^\n]*\n).*?(# END HW PATHS)", lambda m: m.group(1) + block + m.group(2), src, flags=re.S)
            p = self.bin / f"{name}.sh"; p.write_text(src); p.chmod(0o755)

    def run_s(self, name, *args, **env):
        e = {**os.environ, "FAKE_DIR": str(self.d), "FAKE_NOW": BEFORE_DEADLINE, **env}
        return subprocess.run(["bash", str(self.bin / f"{name}.sh"), *args], capture_output=True, text=True, env=e)

    def prop(self, u, p):
        f = self.d / "w" / u
        if not f.exists():
            return ""
        for line in f.read_text().splitlines():
            if line.startswith(p + "="):
                return line.split("=", 1)[1]
        return ""

    def calls(self):
        return (self.d / "calls.log").read_text().splitlines() if (self.d / "calls.log").exists() else []

    def state(self):
        return (self.d / "state" / "state").read_text()

    def active(self):
        return sorted(x.name for x in (self.d / "active").iterdir())

    def sp(self):
        return [c for c in self.calls() if "set-property" in c]

    def assert_forbidden_never_touched(self):
        joined = "\n".join(self.calls())
        for bad in FORBIDDEN_TOUCH:
            self.assertNotIn(bad, joined, f"{bad} touched in systemctl calls: {joined}")
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")
        self.assertEqual(self.prop("user.slice", "MemoryLow"), str(8 * G))
        self.assertEqual(self.prop("user-997.slice", "MemoryLow"), str(8 * G))
        self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(8 * G))
        self.assertEqual(self.prop("orca-worker.service", "CPUWeight"), "100")

    # ---- root: ci-priority ---------------------------------------------------

    def test_dry_changes_nothing(self):
        r = self.run_s("ci-priority")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for u in CI_UNITS:
            self.assertIn(u, r.stdout)
        self.assertIn("CPUWeight=800", r.stdout)
        self.assertIn("IOWeight=800", r.stdout)
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]")
        self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "IOWeight"), "200")
        self.assertFalse((self.d / "state").exists())
        self.assertFalse((self.d / "units" / "hw-ci-priority-restore.timer").exists())
        self.assertFalse([c for c in self.calls() if not c.startswith("show")])
        self.assert_forbidden_never_touched()

    def test_apply_sets_weights_and_io_state_timer_never_touches_user_slice(self):
        r = self.run_s("ci-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        for u in CI_UNITS:
            self.assertEqual(self.prop(u, "CPUWeight"), "800", u)
            self.assertEqual(self.prop(u, "IOWeight"), "800", u)
        st = self.state()
        self.assertIn("weight system-hwci.slice unset", st)
        self.assertIn("weight github-runner-4.service 100", st)
        self.assertIn("weight github-runner-hollywool-ru.service unset", st)
        self.assertIn("io system-hwci.slice unset", st)
        self.assertIn("io github-runner-4.service unset", st)
        self.assertIn("io github-runner-hollywool-ru.service 200", st)
        self.assertIn("complete", st)
        self.assertTrue((self.d / "libexec" / "rollback.sh").exists())
        svc = (self.d / "units" / "hw-ci-priority-restore.service").read_text()
        self.assertIn("Restart=on-failure", svc)
        self.assertIn("StartLimitIntervalSec=0", svc)
        self.assertIn("OnCalendar=2026-11-18 12:00:00 UTC", (self.d / "units" / "hw-ci-priority-restore.timer").read_text())
        self.assertIn("hw-ci-priority-restore.timer", self.active())
        self.assert_forbidden_never_touched()

    def test_timer_installed_before_changes(self):
        self.run_s("ci-priority", "--apply")
        calls = self.calls()
        first_enable = next(i for i, c in enumerate(calls) if c.startswith("enable"))
        first_set = next(i for i, c in enumerate(calls) if c.startswith("set-property"))
        self.assertLess(first_enable, first_set)

    def test_timer_failure_changes_nothing(self):
        r = self.run_s("ci-priority", "--apply", FAKE_ENABLE_FAIL="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ничего не менял", r.stdout)
        self.assertFalse((self.d / "state" / "state").exists())
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]")
        self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")

    def test_reapply_keeps_original_values(self):
        self.run_s("ci-priority", "--apply")
        st1 = self.state()
        r = self.run_s("ci-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state(), st1)
        self.assertEqual(st1.count("complete"), 1)
        for u in CI_UNITS:
            self.assertEqual(self.prop(u, "CPUWeight"), "800")
            self.assertEqual(self.prop(u, "IOWeight"), "800")
        self.assert_forbidden_never_touched()

    def test_refuses_after_deadline(self):
        r = self.run_s("ci-priority", "--apply", FAKE_NOW=str(RESTORE_AT_EPOCH))
        self.assertEqual(r.returncode, 1)
        self.assertIn("срок", r.stdout)
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]")
        self.assertFalse((self.d / "state").exists())
        r = self.run_s("ci-priority", FAKE_NOW=str(RESTORE_AT_EPOCH))
        self.assertEqual(r.returncode, 1)
        self.assert_forbidden_never_touched()

    def test_read_failure_aborts_without_changes(self):
        for prop in ("LoadState", "CPUWeight", "IOWeight"):
            with self.subTest(prop=prop):
                self.reset()
                r = self.run_s("ci-priority", "--apply", FAKE_SHOW_FAIL=f"{prop}:github-runner-4.service")
                self.assertEqual(r.returncode, 1)
                self.assertIn("не прочитал", r.stdout)
                self.assertFalse((self.d / "state" / "state").exists())
                self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]")
                self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")
                self.assertEqual(self.prop("github-runner-hollywool-ru.service", "IOWeight"), "200")

    def test_unloaded_unit_skipped(self):
        (self.d / "w" / "github-runner-4.service").unlink()
        r = self.run_s("ci-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("github-runner-4.service", self.state())
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "800")
        self.assertEqual(self.prop("system-hwci.slice", "IOWeight"), "800")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "CPUWeight"), "800")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "IOWeight"), "800")
        self.assert_forbidden_never_touched()

    def test_bad_arg(self):
        self.assertEqual(self.run_s("ci-priority", "--aply").returncode, 2)
        self.assertEqual(self.run_s("ci-priority-rollback", "x").returncode, 2)

    # ---- root: ci-priority-rollback ------------------------------------------

    def test_rollback_restores_exact_values_unset_and_number(self):
        self.run_s("ci-priority", "--apply")
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        # unset stays unset ([not set]), numbers restored to exact previous numbers:
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]")
        self.assertEqual(self.prop("system-hwci.slice", "IOWeight"), "[not set]")
        self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")
        self.assertEqual(self.prop("github-runner-4.service", "IOWeight"), "[not set]")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "CPUWeight"), "[not set]")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "IOWeight"), "200")
        self.assertFalse((self.d / "state" / "state").exists())
        self.assertFalse((self.d / "units" / "hw-ci-priority-restore.timer").exists())
        self.assertNotIn("hw-ci-priority-restore.timer", self.active())
        self.assertEqual(self.run_s("ci-priority-rollback", "--apply").returncode, 0)
        self.assert_forbidden_never_touched()

    def test_rollback_without_state_changes_nothing(self):
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.sp())
        self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")
        self.assert_forbidden_never_touched()

    def test_rollback_continues_after_failure_and_keeps_state(self):
        self.run_s("ci-priority", "--apply")
        r = self.run_s("ci-priority-rollback", "--apply", FAKE_SETPROP_FAIL="system-hwci.slice")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: set-property system-hwci.slice", r.stdout)
        self.assertEqual(self.prop("github-runner-4.service", "CPUWeight"), "100")
        self.assertEqual(self.prop("github-runner-hollywool-ru.service", "IOWeight"), "200")
        self.assertTrue((self.d / "state" / "state").exists())
        self.assertTrue((self.d / "units" / "hw-ci-priority-restore.timer").exists())
        r2 = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r2.returncode, 0, r2.stdout)

    def test_rollback_dry_changes_nothing(self):
        self.run_s("ci-priority", "--apply")
        self.assertEqual(self.run_s("ci-priority-rollback").returncode, 0)
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "800")
        self.assertTrue((self.d / "state" / "state").exists())
        self.assert_forbidden_never_touched()

    def test_rollback_validates_state_before_systemctl(self):
        self.run_s("ci-priority", "--apply")
        with open(self.d / "state" / "state", "a") as f:
            f.write("weight user.slice 100\nio sshd.service 1\nio system-hwci.slice 800;rm\n")
        n0 = len(self.calls())
        r = self.run_s("ci-priority-rollback", "--apply")
        calls = "\n".join(self.calls()[n0:])
        self.assertNotIn("user.slice", calls)
        self.assertNotIn("sshd", calls)
        self.assertNotIn("800;rm", calls)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL", r.stdout)
        self.assertTrue((self.d / "state" / "state").exists())
        self.assertTrue((self.d / "units" / "hw-ci-priority-restore.timer").exists())
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "800")
        self.assertEqual(self.prop("github-runner-4.service", "IOWeight"), "800")

    def test_rollback_empty_state_fails_without_changes(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("")
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())
        self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_missing_complete_marker_fails(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("weight system-hwci.slice unset\nio system-hwci.slice unset\n")
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())
        self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_unknown_kind_line_fails(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("weight system-hwci.slice unset\nlow system-hwci.slice 0\ncomplete\n")
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())

    def test_rollback_rejects_corrupt_state_variants(self):
        for name, corrupt in CORRUPT_STATES.items():
            with self.subTest(name=name):
                self.reset()
                self.run_s("ci-priority", "--apply")
                (self.d / "state" / "state").write_text(corrupt)
                n0 = len(self.calls())
                r = self.run_s("ci-priority-rollback", "--apply")
                calls = self.calls()[n0:]
                self.assertEqual(r.returncode, 1, name + r.stdout)
                self.assertIn("FAIL", r.stdout, name)
                self.assertFalse([c for c in calls if "set-property" in c], name)
                self.assertTrue((self.d / "state" / "state").exists(), name)
                self.assertTrue((self.d / "units" / "hw-ci-priority-restore.timer").exists(), name)
                self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "800", name)

    def test_apply_and_rollback_reject_the_same_corrupt_state(self):
        for name, corrupt in CORRUPT_STATES.items():
            with self.subTest(name=name):
                self.reset()
                (self.d / "state").mkdir(parents=True)
                (self.d / "state" / "state").write_text(corrupt)
                r = self.run_s("ci-priority", "--apply")
                self.assertEqual(r.returncode, 1, name + r.stdout)
                self.assertIn("FAIL", r.stdout, name)
                self.assertFalse(self.sp(), name)
                self.assertFalse((self.d / "units" / "hw-ci-priority-restore.timer").exists(), name)
                self.assertFalse((self.d / "libexec" / "rollback.sh").exists(), name)
                self.assertTrue((self.d / "state" / "state").exists(), name)
                self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "[not set]", name)

    def test_snapshot_rule_identical_in_both_scripts(self):
        def fn(text):
            return re.search(r"^validate_state\(\) \{.*?^\}\n", text, re.S | re.M)
        a = fn((RS / "ci-priority.sh").read_text())
        b = fn((RS / "ci-priority-rollback.sh").read_text())
        self.assertIsNotNone(a, "в ci-priority.sh нет validate_state")
        self.assertIsNotNone(b, "в ci-priority-rollback.sh нет validate_state")
        self.assertEqual(a.group(0), b.group(0))
        self.assertIn('"${WEIGHT_UNITS}"', a.group(0))
        self.assertIn('"${IO_UNITS}"', a.group(0))

    def test_weight_idle_roundtrip(self):
        f = self.d / "w" / "system-hwci.slice"
        f.write_text(f.read_text().replace("CPUWeight=[not set]", "CPUWeight=idle"))
        self.run_s("ci-priority", "--apply")
        self.assertIn("weight system-hwci.slice idle", self.state())
        r = self.run_s("ci-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "idle")

    def test_control_wrong_expectation_is_red(self):
        self.run_s("ci-priority", "--apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.prop("system-hwci.slice", "IOWeight"), "[not set]")
        self.run_s("ci-priority-rollback", "--apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.prop("system-hwci.slice", "CPUWeight"), "800")


if __name__ == "__main__":
    unittest.main()
