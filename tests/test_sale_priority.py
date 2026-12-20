"""Tests for root-scripts/sale-priority{,-rollback}.sh with a fake systemctl (no root, no host changes)."""
import os, pathlib, re, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "root-scripts"
RUNNERS = ["github-runner-2.service", "actions.runner.Vostos007-Dashboard.dash-1.service", "github-runner.service",
           "github-runner2.service", "github-runner-site_1.service"]
RESTORE_AT_EPOCH = 1794776430  # 2026-11-15T21:00:30Z, the deadline in sale-priority.sh
BEFORE_DEADLINE = str(RESTORE_AT_EPOCH - 86400)  # tests run at a fixed time, not the real clock
WEIGHTS0 = {"user.slice": "[not set]", "orca-worker.service": "100", "ollama.service": "500", "system-hwci.slice": "100"}

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
D="$FAKE_DIR"; echo "$*" >> "$D/calls.log"
case "$1" in
  list-units) for f in "$D"/active/*; do [ -e "$f" ] && printf '%s loaded active running x\n' "$(basename "$f")"; done; exit 0 ;;
  stop) [ "${FAKE_STOP_FAIL:-}" = "$2" ] && exit 1; rm -f "$D/active/$2"; exit 0 ;;
  start) touch "$D/active/$2"; exit 0 ;;
  is-active) [ "$2" = "-q" ] && shift; [ -f "$D/active/$2" ] ;;
  show) p="$3"; u="$5"; [ "${FAKE_SHOW_FAIL:-}" = "$p:$u" ] && exit 1
     if [ "$p" = LoadState ]; then [ -f "$D/w/$u" ] && echo loaded || echo not-found; exit 0; fi
     cat "$D/w/$u" 2>/dev/null || echo "[not set]"; exit 0 ;;
  set-property) u="$3"; [ "${FAKE_SETPROP_FAIL:-}" = "$u" ] && exit 1; echo "${4#CPUWeight=}" > "$D/w/$u"; exit 0 ;;
  enable) [ -n "${FAKE_ENABLE_FAIL:-}" ] && exit 1; [ "$2" = "--now" ] && touch "$D/active/$3"; exit 0 ;;
  disable) shift; [ "$1" = "--now" ] && shift; rm -f "$D/active/$1"; exit 0 ;;
  daemon-reload) exit 0 ;;
esac
exit 0
"""


class T(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        for sub in ("active", "w", "units"):
            (self.d / sub).mkdir()
        for u in RUNNERS + ["nginx.service", "github-runnerish.timer"]:
            (self.d / "active" / u).touch()
        for u, w in WEIGHTS0.items():
            (self.d / "w" / u).write_text(w + "\n")
        sc = self.d / "systemctl"; sc.write_text(FAKE_SYSTEMCTL); sc.chmod(0o755)
        self.bin = self.d / "rs"; self.bin.mkdir()
        for name in ("sale-priority", "sale-priority-rollback"):
            src = (ROOT / f"{name}.sh").read_text()
            block = (f'HW_SYSTEMCTL="{sc}"\nHW_CG="{self.d}/cg"\nHW_STATE_DIR="{self.d}/state"\n'
                     f'HW_UNIT_DIR="{self.d}/units"\nHW_LIBEXEC="{self.d}/libexec"\nHW_NOW="${{FAKE_NOW:-}}"\nHW_LOCK_WAIT=1\n')
            src = re.sub(r"(# BEGIN HW PATHS[^\n]*\n).*?(# END HW PATHS)", lambda m: m.group(1) + block + m.group(2), src, flags=re.S)
            p = self.bin / f"{name}.sh"; p.write_text(src); p.chmod(0o755)

    def run_s(self, name, *args, **env):
        e = {**os.environ, "FAKE_DIR": str(self.d), "FAKE_NOW": BEFORE_DEADLINE, **env}
        return subprocess.run(["bash", str(self.bin / f"{name}.sh"), *args], capture_output=True, text=True, env=e)

    def w(self, u):
        return (self.d / "w" / u).read_text().strip()

    def active(self):
        return sorted(x.name for x in (self.d / "active").iterdir())

    def state(self):
        return (self.d / "state" / "state").read_text()

    def test_dry_changes_nothing(self):
        r = self.run_s("sale-priority"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("github-runner-2.service", r.stdout); self.assertNotIn("nginx", r.stdout)
        self.assertEqual(self.w("ollama.service"), "500"); self.assertIn("github-runner.service", self.active())
        self.assertFalse((self.d / "state").exists()); self.assertFalse((self.d / "units" / "hw-sale-priority-restore.timer").exists())

    def test_apply_stops_all_runner_names_sets_weights_timer(self):
        r = self.run_s("sale-priority", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        self.assertEqual(self.active(), ["github-runnerish.timer", "hw-sale-priority-restore.timer", "nginx.service"])
        self.assertEqual([self.w(u) for u in WEIGHTS0], ["1000", "20", "20", "10"])
        st = self.state()
        self.assertIn("weight user.slice unset", st); self.assertIn("weight ollama.service 500", st)
        self.assertIn("weights-complete", st); self.assertIn("unit github-runner-site_1.service", st)
        svc = (self.d / "units" / "hw-sale-priority-restore.service").read_text()
        self.assertIn("Restart=on-failure", svc); self.assertIn("StartLimitIntervalSec=0", svc)
        self.assertIn("OnCalendar=2026-11-15 21:00:30 UTC", (self.d / "units" / "hw-sale-priority-restore.timer").read_text())

    def test_timer_installed_before_changes(self):
        self.run_s("sale-priority", "--apply")
        calls = (self.d / "calls.log").read_text().splitlines()
        first_enable = next(i for i, c in enumerate(calls) if c.startswith("enable"))
        first_stop = next(i for i, c in enumerate(calls) if c.startswith("stop"))
        first_set = next(i for i, c in enumerate(calls) if c.startswith("set-property"))
        self.assertLess(first_enable, first_stop); self.assertLess(first_enable, first_set)

    def test_timer_failure_changes_nothing(self):
        r = self.run_s("sale-priority", "--apply", FAKE_ENABLE_FAIL="1")
        self.assertEqual(r.returncode, 1); self.assertIn("ничего не менял", r.stdout)
        self.assertIn("github-runner.service", self.active()); self.assertEqual(self.w("ollama.service"), "500")
        self.assertFalse((self.d / "state" / "state").exists())

    def test_inactive_unit_weight_from_systemd_not_invented(self):
        # ollama остановлена (cgroup нет), drop-in даёт 500 — в состояние идёт 500, а не 100
        r = self.run_s("sale-priority", "--apply"); self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("weight ollama.service 500", self.state())

    def test_missing_unit_skipped(self):
        (self.d / "w" / "ollama.service").unlink()
        r = self.run_s("sale-priority", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("ollama", self.state()); self.assertFalse((self.d / "w" / "ollama.service").exists())

    def test_partial_state_refused(self):
        (self.d / "state").mkdir(); (self.d / "state" / "state").write_text("weight user.slice unset\n")
        r = self.run_s("sale-priority", "--apply")
        self.assertEqual(r.returncode, 1); self.assertIn("неполное", r.stdout)
        self.assertIn("github-runner.service", self.active())

    def test_reapply_keeps_original_weights(self):
        self.run_s("sale-priority", "--apply")
        (self.d / "active" / "github-runner-9.service").touch()
        r = self.run_s("sale-priority", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        st = self.state()
        self.assertIn("weight ollama.service 500", st); self.assertEqual(st.count("weights-complete"), 1)
        self.assertIn("unit github-runner-9.service", st); self.assertNotIn("github-runner-9.service", self.active())

    def test_rollback_restores_everything(self):
        self.run_s("sale-priority", "--apply")
        r = self.run_s("sale-priority-rollback", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        self.assertEqual(self.active(), sorted(RUNNERS + ["nginx.service", "github-runnerish.timer"]))
        self.assertEqual([self.w(u) for u in WEIGHTS0], ["100", "100", "500", "100"])
        self.assertFalse((self.d / "state" / "state").exists())
        self.assertFalse((self.d / "units" / "hw-sale-priority-restore.timer").exists())
        self.assertEqual(self.run_s("sale-priority-rollback", "--apply").returncode, 0)

    def test_rollback_continues_after_failure_and_keeps_state(self):
        self.run_s("sale-priority", "--apply")
        r = self.run_s("sale-priority-rollback", "--apply", FAKE_SETPROP_FAIL="user.slice")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL: set-property user.slice", r.stdout)
        self.assertIn("github-runner.service", self.active())          # раннеры запущены несмотря на сбой
        self.assertEqual(self.w("ollama.service"), "500")
        self.assertTrue((self.d / "state" / "state").exists())         # состояние осталось для повтора
        self.assertTrue((self.d / "units" / "hw-sale-priority-restore.timer").exists())
        r2 = self.run_s("sale-priority-rollback", "--apply"); self.assertEqual(r2.returncode, 0, r2.stdout)

    def test_rollback_dry_changes_nothing(self):
        self.run_s("sale-priority", "--apply")
        self.assertEqual(self.run_s("sale-priority-rollback").returncode, 0)
        self.assertEqual(self.w("user.slice"), "1000"); self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_ignores_foreign_lines(self):
        self.run_s("sale-priority", "--apply")
        with open(self.d / "state" / "state", "a") as f:
            f.write("unit nginx.service\nweight sshd.service 1\nweight user.slice 5;rm\n")
        r = self.run_s("sale-priority-rollback", "--apply")
        calls = (self.d / "calls.log").read_text()
        self.assertNotIn("start nginx.service", calls)
        self.assertNotIn("sshd", calls)
        self.assertEqual(r.returncode, 1)   # плохой вес — FAIL, состояние остаётся

    def test_weight_read_failure_aborts_without_changes(self):
        for prop in ("CPUWeight", "LoadState"):
            with self.subTest(prop=prop):
                r = self.run_s("sale-priority", "--apply", FAKE_SHOW_FAIL=f"{prop}:ollama.service")
                self.assertEqual(r.returncode, 1); self.assertIn("не прочитал", r.stdout)
                self.assertFalse((self.d / "state" / "state").exists())
                self.assertEqual(self.w("ollama.service"), "500"); self.assertEqual(self.w("user.slice"), "[not set]")
                self.assertIn("github-runner.service", self.active())

    def hold_lock(self):
        (self.d / "state").mkdir(exist_ok=True)
        return subprocess.Popen(["flock", str(self.d / "state" / "lock"), "sleep", "5"])

    def test_apply_waits_for_lock(self):
        h = self.hold_lock()
        try:
            import time; time.sleep(0.3)
            r = self.run_s("sale-priority", "--apply")
        finally:
            h.kill(); h.wait()
        self.assertEqual(r.returncode, 1); self.assertIn("замок", r.stdout)
        self.assertIn("github-runner.service", self.active()); self.assertEqual(self.w("ollama.service"), "500")

    def test_rollback_waits_for_lock(self):
        self.run_s("sale-priority", "--apply")
        h = self.hold_lock()
        try:
            import time; time.sleep(0.3)
            r = self.run_s("sale-priority-rollback", "--apply")
        finally:
            h.kill(); h.wait()
        self.assertEqual(r.returncode, 1); self.assertIn("замок", r.stdout)
        self.assertTrue((self.d / "state" / "state").exists()); self.assertEqual(self.w("user.slice"), "1000")

    def test_refuses_after_deadline(self):
        r = self.run_s("sale-priority", "--apply", FAKE_NOW=str(RESTORE_AT_EPOCH))
        self.assertEqual(r.returncode, 1); self.assertIn("срок", r.stdout)
        self.assertIn("github-runner.service", self.active())

    def test_bad_arg(self):
        self.assertEqual(self.run_s("sale-priority", "--aply").returncode, 2)
        self.assertEqual(self.run_s("sale-priority-rollback", "x").returncode, 2)

    def test_stop_failure_reported(self):
        r = self.run_s("sale-priority", "--apply", FAKE_STOP_FAIL="github-runner.service")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL: stop github-runner.service", r.stdout)
        self.assertEqual(self.w("orca-worker.service"), "20")   # остальное всё равно применено


if __name__ == "__main__":
    unittest.main()
