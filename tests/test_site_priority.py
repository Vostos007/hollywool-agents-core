"""Tests for root-scripts/site-priority{,-rollback}.sh and ops/site-priority/user-priority.sh
with a fake systemctl and fake docker (no root, no host changes)."""
import os, pathlib, re, subprocess, tempfile, time, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RS = ROOT / "root-scripts"
OPS = ROOT / "ops" / "site-priority"
RESTORE_AT_EPOCH = 1796072430  # 2026-11-30T21:00:30Z, the deadline in site-priority.sh
DEADLINE_USER = 1796072400     # 2026-11-30T21:00:00Z, DEADLINE in user-priority.sh
BEFORE_DEADLINE = str(RESTORE_AT_EPOCH - 86400)  # tests run at a fixed time, not the real clock
G = 1024 * 1024 * 1024
# unit -> initial properties as real `systemctl show` would report them (MemoryLow in bytes or infinity)
UNITS0 = {
    "user.slice": {"CPUWeight": "100", "MemoryLow": "0"},
    "user-997.slice": {"MemoryLow": "0"},
    "user@997.service": {"MemoryLow": str(G)},  # прежний 1G: откат должен вернуть ровно его
}
SITE = {"rufo-live-app": "aaa111", "rufo-live-db": "bbb222", "rufo-live-web": "ccc333", "rufo-live-cron": "ddd444"}
FOREIGN = {"other-app": "eee555"}
# испорченные снимки состояния: один и тот же набор должны отвергать и откат, и повторный --apply
CORRUPT_STATES = {
    "marker_with_tail": "weight user.slice 100\nlow user.slice 0\ncomplete extra\ncomplete\n",
    "value_with_tail": "weight user.slice 100 junk\nlow user.slice 0\ncomplete\n",
    "line_after_marker": "weight user.slice 100\ncomplete\nlow user.slice 0\n",
    "blank_line": "weight user.slice 100\n\ncomplete\n",
    "two_markers": "weight user.slice 100\ncomplete\ncomplete\n",
    "unknown_unit": "weight sshd.service 1\ncomplete\n",
    "bad_value": "low user.slice 8G;rm\ncomplete\n",
    "truncated_field": "low user@997.service\ncomplete\n",
    "vertical_tab": "weight\x0buser.slice\x0b100\ncomplete\n",
    "nul_byte": "weight user.slice 1\x0000\ncomplete\n",
}

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
D="$FAKE_DIR"; echo "$*" >> "$D/calls.log"
[ -n "${FAKE_SC_HANG:-}" ] && case " $* " in *"${FAKE_SC_HANG}"*) exec sleep "${FAKE_SLEEP:-30}" ;; esac
[ "$1" = "--user" ] && shift
bytes_of() { case "$1" in
  *G) echo $(( ${1%G} * 1024 * 1024 * 1024 )) ;;
  *M) echo $(( ${1%M} * 1024 * 1024 )) ;;
  *K) echo $(( ${1%K} * 1024 )) ;;
  *T) echo $(( ${1%T} * 1024 * 1024 * 1024 * 1024 )) ;;
  *) echo "$1" ;;
esac; }
case "$1" in
  show) p="$3"; u="$5"; [ "${FAKE_SHOW_FAIL:-}" = "$p:$u" ] && exit 1
     if [ "$p" = LoadState ]; then [ -f "$D/w/$u" ] && echo loaded || echo not-found; exit 0; fi
     grep -m1 "^${p}=" "$D/w/$u" 2>/dev/null | cut -d= -f2-; exit 0 ;;
  set-property) u="$3"; [ "${FAKE_SETPROP_FAIL:-}" = "$u" ] && exit 1
     shift 3
     for kv in "$@"; do k="${kv%%=*}"; v="${kv#*=}"
       [ "$k" = MemoryLow ] && v="$(bytes_of "$v")"   # как реальный systemd: show отдаёт байты
       touch "$D/w/$u"
       grep -v "^${k}=" "$D/w/$u" > "$D/w/$u.t" 2>/dev/null
       echo "${k}=${v}" >> "$D/w/$u.t"; mv "$D/w/$u.t" "$D/w/$u"
     done; exit 0 ;;
  enable) [ "${FAKE_ENABLE_FAIL:-}" = "$3" ] && exit 1; [ "$2" = "--now" ] && touch "$D/active/$3"; exit 0 ;;
  disable) shift; [ "$1" = "--now" ] && shift; rm -f "$D/active/$1"; exit 0 ;;
  stop) [ "${FAKE_STOP_FAIL:-}" = "$2" ] && exit 1; rm -f "$D/active/$2"; exit 0 ;;
  start) touch "$D/active/$2"; exit 0 ;;
  is-active) [ "$2" = "-q" ] && shift; [ -n "${FAKE_ISACTIVE_FAIL:-}" ] && exit 1; [ -f "$D/active/$2" ] ;;
  daemon-reload) exit 0 ;;
esac
exit 0
"""

FAKE_DOCKER = r"""#!/usr/bin/env bash
D="$FAKE_DIR/containers"
echo "$*" >> "$FAKE_DIR/docker.log"
[ -n "${FAKE_DOCKER_HANG:-}" ] && [ "${FAKE_DOCKER_HANG}" = "${4:-}" ] && exec sleep "${FAKE_SLEEP:-30}"
case "$1" in
  inspect) c="$4"; [ -f "$D/$c" ] && { cat "$D/$c"; exit 0; }; exit 1 ;;
  ps) for f in "$D"/*; do [ -e "$f" ] && basename "$f"; done; exit 0 ;;
esac
exit 1
"""


class T(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.home = self.d / "home"
        for sub in ("active", "w", "units", "containers"):
            (self.d / sub).mkdir()
        for u, props in UNITS0.items():
            (self.d / "w" / u).write_text("".join(f"{k}={v}\n" for k, v in props.items()))
        for name, cid in {**SITE, **FOREIGN}.items():
            (self.d / "containers" / name).write_text(cid + "\n")
        sc = self.d / "systemctl"; sc.write_text(FAKE_SYSTEMCTL); sc.chmod(0o755)
        dc = self.d / "docker"; dc.write_text(FAKE_DOCKER); dc.chmod(0o755)
        self.bin = self.d / "rs"; self.bin.mkdir()
        for name in ("site-priority", "site-priority-rollback"):
            src = (RS / f"{name}.sh").read_text()
            block = (f'HW_SYSTEMCTL="{sc}"\nHW_STATE_DIR="{self.d}/state"\nHW_UNIT_DIR="{self.d}/units"\n'
                     f'HW_LIBEXEC="{self.d}/libexec"\nHW_NOW="${{FAKE_NOW:-}}"\nHW_LOCK_WAIT=1\n')
            src = re.sub(r"(# BEGIN HW PATHS[^\n]*\n).*?(# END HW PATHS)", lambda m: m.group(1) + block + m.group(2), src, flags=re.S)
            p = self.bin / f"{name}.sh"; p.write_text(src); p.chmod(0o755)
        usrc = (OPS / "user-priority.sh").read_text()
        ublock = (f'HW_SYSTEMCTL="{sc}"\nHW_DOCKER="{dc}"\nHW_DATE="${{FAKE_DATE:-date}}"\nHW_HOME="{self.home}"\n'
                  f'HW_OFF_MARK="${{FAKE_OFF_MARK:-{self.home}/.local/share/hw-site-priority/disabled}}"\n'
                  f'HW_NOW="${{FAKE_NOW:-}}"\nHW_LOCK_WAIT="${{FAKE_LOCK_WAIT:-10}}"\n'
                  f'HW_TIMEOUT="${{FAKE_TIMEOUT:-30}}"\n')
        usrc = re.sub(r"(# BEGIN HW PATHS[^\n]*\n).*?(# END HW PATHS)", lambda m: m.group(1) + ublock + m.group(2), usrc, flags=re.S)
        up = self.bin / "user-priority.sh"; up.write_text(usrc); up.chmod(0o755)
        self.installed = self.home / ".local/share/hw-site-priority/user-priority.sh"

    def run_s(self, name, *args, **env):
        e = {**os.environ, "FAKE_DIR": str(self.d), "FAKE_NOW": BEFORE_DEADLINE, **env}
        return subprocess.run(["bash", str(self.bin / f"{name}.sh"), *args], capture_output=True, text=True, env=e)

    def run_u(self, *args, **env):
        e = {**os.environ, "FAKE_DIR": str(self.d), "FAKE_NOW": BEFORE_DEADLINE, "HOME": str(self.home), **env}
        return subprocess.run(["bash", str(self.bin / "user-priority.sh"), *args], capture_output=True, text=True, env=e)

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

    def log(self):
        return self.installed.parent.joinpath("user-priority.log").read_text()

    def active(self):
        return sorted(x.name for x in (self.d / "active").iterdir())

    def sp(self):
        # вызовы set-property в журнале: у пользовательского скрипта строка начинается с "--user set-property"
        return [c for c in self.calls() if "set-property" in c]

    def world(self):
        return {p.name: p.read_text() for p in sorted((self.d / "w").iterdir())}

    # ---- root: site-priority -------------------------------------------------

    def test_dry_changes_nothing(self):
        r = self.run_s("site-priority")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("user@997.service", r.stdout); self.assertIn("MemoryLow=8G", r.stdout)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")
        self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(G))
        self.assertFalse((self.d / "state").exists())
        self.assertFalse((self.d / "units" / "hw-site-priority-restore.timer").exists())
        self.assertFalse([c for c in self.calls() if not c.startswith("show")])

    def test_apply_sets_weights_lows_state_timer_no_runner_stops(self):
        r = self.run_s("site-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")
        for u in UNITS0:
            self.assertEqual(self.prop(u, "MemoryLow"), str(8 * G), u)
        st = self.state()
        self.assertIn("weight user.slice 100", st)
        self.assertIn("low user.slice 0", st)
        self.assertIn("low user-997.slice 0", st)
        self.assertIn(f"low user@997.service {G}", st)
        self.assertIn("complete", st)
        self.assertTrue((self.d / "libexec" / "rollback.sh").exists())
        svc = (self.d / "units" / "hw-site-priority-restore.service").read_text()
        self.assertIn("Restart=on-failure", svc); self.assertIn("StartLimitIntervalSec=0", svc)
        self.assertIn("OnCalendar=2026-11-30 21:00:30 UTC", (self.d / "units" / "hw-site-priority-restore.timer").read_text())
        self.assertIn("hw-site-priority-restore.timer", self.active())
        self.assertFalse([c for c in self.calls() if c.startswith("stop")])  # раннеры CI не тронуты

    def test_timer_installed_before_changes(self):
        self.run_s("site-priority", "--apply")
        calls = self.calls()
        first_enable = next(i for i, c in enumerate(calls) if c.startswith("enable"))
        first_set = next(i for i, c in enumerate(calls) if c.startswith("set-property"))
        self.assertLess(first_enable, first_set)

    def test_reapply_keeps_original_values(self):
        self.run_s("site-priority", "--apply")
        st1 = self.state()
        r = self.run_s("site-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state(), st1)  # прежние значения не перезаписаны
        self.assertEqual(st1.count("complete"), 1)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")

    def test_refuses_after_deadline(self):
        r = self.run_s("site-priority", "--apply", FAKE_NOW=str(RESTORE_AT_EPOCH))
        self.assertEqual(r.returncode, 1); self.assertIn("срок", r.stdout)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")
        self.assertFalse((self.d / "state").exists())
        r = self.run_s("site-priority", FAKE_NOW=str(RESTORE_AT_EPOCH))  # и сухой прогон отказывает
        self.assertEqual(r.returncode, 1)

    def test_read_failure_aborts_without_changes(self):
        for prop in ("CPUWeight", "MemoryLow"):
            unit = "user.slice" if prop == "CPUWeight" else "user@997.service"
            with self.subTest(prop=prop):
                r = self.run_s("site-priority", "--apply", FAKE_SHOW_FAIL=f"{prop}:{unit}")
                self.assertEqual(r.returncode, 1); self.assertIn("не прочитал", r.stdout)
                self.assertFalse((self.d / "state" / "state").exists())
                self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")
                self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(G))

    def test_unloaded_unit_skipped(self):
        (self.d / "w" / "user-997.slice").unlink()
        r = self.run_s("site-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("user-997.slice", self.state())
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")  # остальное применено

    def test_garbage_low_stored_as_zero(self):
        f = self.d / "w" / "user.slice"
        f.write_text(f.read_text().replace("MemoryLow=0", "MemoryLow=junk"))
        r = self.run_s("site-priority", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("low user.slice 0", self.state())

    def test_bad_arg(self):
        self.assertEqual(self.run_s("site-priority", "--aply").returncode, 2)
        self.assertEqual(self.run_s("site-priority-rollback", "x").returncode, 2)

    # ---- root: site-priority-rollback ----------------------------------------

    def test_rollback_restores_exact_values_including_low(self):
        self.run_s("site-priority", "--apply")
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")
        self.assertEqual(self.prop("user.slice", "MemoryLow"), "0")
        self.assertEqual(self.prop("user-997.slice", "MemoryLow"), "0")
        self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(G))  # ровно прежний 1G, не 0
        self.assertFalse((self.d / "state" / "state").exists())
        self.assertFalse((self.d / "units" / "hw-site-priority-restore.timer").exists())
        self.assertNotIn("hw-site-priority-restore.timer", self.active())
        self.assertEqual(self.run_s("site-priority-rollback", "--apply").returncode, 0)  # повтор безопасен

    def test_rollback_without_state_changes_nothing(self):
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("set-property")])
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")

    def test_rollback_continues_after_failure_and_keeps_state(self):
        self.run_s("site-priority", "--apply")
        r = self.run_s("site-priority-rollback", "--apply", FAKE_SETPROP_FAIL="user.slice")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL: set-property user.slice", r.stdout)
        self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(G))  # остальные возвращены ровно
        self.assertTrue((self.d / "state" / "state").exists())             # состояние осталось для повтора
        self.assertTrue((self.d / "units" / "hw-site-priority-restore.timer").exists())
        r2 = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r2.returncode, 0, r2.stdout)

    def test_rollback_dry_changes_nothing(self):
        self.run_s("site-priority", "--apply")
        self.assertEqual(self.run_s("site-priority-rollback").returncode, 0)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")
        self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_validates_state_before_systemctl(self):
        self.run_s("site-priority", "--apply")
        with open(self.d / "state" / "state", "a") as f:
            f.write("low app.slice 5G\nweight sshd.service 1\nlow user.slice 8G;rm\nweight user.slice unset\n")
        r = self.run_s("site-priority-rollback", "--apply")
        calls = "\n".join(self.calls())
        self.assertNotIn("app.slice", calls)         # чужой юнит не доходит до systemctl
        self.assertNotIn("sshd", calls)
        self.assertNotIn("8G;rm", calls)             # испорченное значение не доходит до systemctl
        self.assertEqual(r.returncode, 1)            # плохое значение — FAIL, состояние остаётся
        self.assertIn("FAIL", r.stdout)
        self.assertTrue((self.d / "state" / "state").exists())
        self.assertTrue((self.d / "units" / "hw-site-priority-restore.timer").exists())  # таймер не удалён
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")     # и корректные строки не применены
        self.assertEqual(self.prop("user@997.service", "MemoryLow"), str(8 * G))  # откат не начался вовсе

    def test_rollback_empty_state_fails_without_changes(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("")
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())
        self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_missing_complete_marker_fails(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("weight user.slice 100\nlow user.slice 0\n")
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())
        self.assertTrue((self.d / "state" / "state").exists())

    def test_rollback_unknown_kind_line_fails(self):
        (self.d / "state").mkdir(parents=True, exist_ok=True)
        (self.d / "state" / "state").write_text("weight user.slice 100\nunit user.slice\nlow user.slice 0\ncomplete\n")
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 1); self.assertIn("FAIL", r.stdout)
        self.assertFalse(self.sp())
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")

    def test_rollback_rejects_corrupt_state_variants(self):
        # маркер — ровно одна строка 'complete' последней; прочее — только известного вида с проверкой полей
        for name, corrupt in CORRUPT_STATES.items():
            with self.subTest(name=name):
                self.reset()
                self.run_s("site-priority", "--apply")
                (self.d / "state" / "state").write_text(corrupt)
                n0 = len(self.calls())
                r = self.run_s("site-priority-rollback", "--apply")
                calls = self.calls()[n0:]
                self.assertEqual(r.returncode, 1, name + r.stdout)
                self.assertIn("FAIL", r.stdout, name)
                self.assertFalse([c for c in calls if "set-property" in c], name)
                self.assertTrue((self.d / "state" / "state").exists(), name)
                self.assertTrue((self.d / "units" / "hw-site-priority-restore.timer").exists(), name)
                self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000", name)  # откат не начался

    def test_apply_and_rollback_reject_the_same_corrupt_state(self):
        # правило проверки снимка в двух скриптах совпадает: один набор порчи отвергают оба
        for name, corrupt in CORRUPT_STATES.items():
            with self.subTest(name=name):
                self.reset()
                (self.d / "state").mkdir(parents=True)
                (self.d / "state" / "state").write_text(corrupt)
                r = self.run_s("site-priority", "--apply")
                self.assertEqual(r.returncode, 1, name + r.stdout)
                self.assertIn("FAIL", r.stdout, name)
                self.assertFalse([c for c in self.calls() if "set-property" in c], name)
                self.assertFalse((self.d / "units" / "hw-site-priority-restore.timer").exists(), name)
                self.assertFalse((self.d / "libexec" / "rollback.sh").exists(), name)
                self.assertTrue((self.d / "state" / "state").exists(), name)
                self.assertEqual(self.prop("user.slice", "CPUWeight"), "100", name)

    def test_snapshot_rule_identical_in_both_scripts(self):
        def fn(text):
            return re.search(r"^validate_state\(\) \{.*?^\}\n", text, re.S | re.M)
        a = fn((RS / "site-priority.sh").read_text())
        b = fn((RS / "site-priority-rollback.sh").read_text())
        self.assertIsNotNone(a, "в site-priority.sh нет validate_state")
        self.assertIsNotNone(b, "в site-priority-rollback.sh нет validate_state")
        self.assertEqual(a.group(0), b.group(0))   # одно правило, буква в букву
        self.assertIn('"${WEIGHT_UNITS}"', a.group(0))
        self.assertIn('"${LOW_UNITS}"', a.group(0))

    def test_weight_idle_roundtrip(self):
        f = self.d / "w" / "user.slice"
        f.write_text(f.read_text().replace("CPUWeight=100", "CPUWeight=idle"))
        self.run_s("site-priority", "--apply")
        self.assertIn("weight user.slice idle", self.state())   # idle хранится как idle, не unset
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "idle")

    def test_weight_notset_roundtrip_returns_100(self):
        f = self.d / "w" / "user.slice"
        f.write_text(f.read_text().replace("CPUWeight=100", "CPUWeight=[not set]"))
        self.run_s("site-priority", "--apply")
        self.assertIn("weight user.slice unset", self.state())
        r = self.run_s("site-priority-rollback", "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")   # unset -> вес по умолчанию 100

    def test_control_wrong_expectation_is_red(self):
        # контроль «от обратного»: намеренно неверное ожидание должно давать красный результат
        self.run_s("site-priority", "--apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.prop("user@997.service", "MemoryLow"), "0")  # на деле 8G
        self.run_s("site-priority-rollback", "--apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.prop("user.slice", "CPUWeight"), "1000")     # на деле 100

    # ---- user: user-priority.sh ----------------------------------------------

    def test_user_apply_sets_site_only(self):
        r = self.run_u("apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK apply", self.log())
        for name, cid in SITE.items():
            s = f"docker-{cid}.scope"
            self.assertEqual(self.prop(s, "CPUWeight"), "300" if name == "rufo-live-cron" else "1000", s)
        self.assertEqual(self.prop("docker-bbb222.scope", "MemoryLow"), str(5 * G))
        self.assertEqual(self.prop("docker-aaa111.scope", "MemoryLow"), str(2 * G))
        self.assertEqual(self.prop("docker-ccc333.scope", "MemoryLow"), str(256 * 1024 * 1024))
        self.assertEqual(self.prop("docker-ddd444.scope", "MemoryLow"), str(256 * 1024 * 1024))
        self.assertEqual(self.prop("user.slice", "MemoryLow"), str(8 * G))
        self.assertEqual(self.prop("user.slice", "CPUWeight"), "100")   # системный вес не трогаем
        self.assertFalse((self.d / "w" / "docker-eee555.scope").exists())  # чужой контейнер не тронут
        self.assertFalse([c for c in self.calls() if "app.slice" in c])    # app.slice не тронут

    def test_user_control_wrong_expectation_is_red(self):
        self.run_u("apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.prop("docker-eee555.scope", "CPUWeight"), "1000")  # чужой не тронут

    def test_user_apply_container_down_warns_others_done(self):
        (self.d / "containers" / "rufo-live-db").unlink()
        r = self.run_u("apply")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("WARN", self.log())
        self.assertIn("rufo-live-db", self.log())
        self.assertEqual(self.prop("docker-aaa111.scope", "CPUWeight"), "1000")  # остальные обработаны

    def test_user_restore_returns_100_and_0(self):
        self.run_u("apply")
        r = self.run_u("restore")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK restore", self.log())
        for cid in SITE.values():
            s = f"docker-{cid}.scope"
            self.assertEqual(self.prop(s, "CPUWeight"), "100", s)
            self.assertEqual(self.prop(s, "MemoryLow"), "0", s)
        self.assertEqual(self.prop("user.slice", "MemoryLow"), "0")
        for t in ("hw-site-priority-keep.timer", "hw-site-priority-restore.timer"):
            self.assertNotIn(t, self.active(), t)

    def test_user_install_writes_units_with_installed_path(self):
        r = self.run_u("install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.installed.exists())
        self.assertEqual(self.installed.stat().st_mode & 0o777, 0o700)
        ud = self.home / ".config/systemd/user"
        svc = (ud / "hw-site-priority-keep.service").read_text()
        self.assertIn(f"ExecStart=/bin/bash {self.installed} apply", svc)
        self.assertNotIn(str(self.bin), svc)  # юниты ссылаются только на установленную копию
        rsvc = (ud / "hw-site-priority-restore.service").read_text()
        self.assertIn(f"ExecStart=/bin/bash {self.installed} restore", rsvc)
        self.assertIn("StartLimitIntervalSec=0", rsvc)   # повтор отката без лимита попыток
        self.assertIn("Restart=on-failure", rsvc)
        self.assertIn("RestartSec=300", rsvc)
        rtimer = (ud / "hw-site-priority-restore.timer").read_text()
        self.assertIn("OnCalendar=2026-11-30 21:00:30 UTC", rtimer)
        self.assertIn("Persistent=true", rtimer)
        ktimer = (ud / "hw-site-priority-keep.timer").read_text()
        self.assertIn("OnUnitActiveSec=5min", ktimer)
        for t in ("hw-site-priority-keep.timer", "hw-site-priority-restore.timer"):
            self.assertIn(t, self.active(), t)  # enable --now обоих таймеров
        self.assertEqual(self.prop("docker-aaa111.scope", "CPUWeight"), "1000")  # затем один apply
        r2 = self.run_u("install")  # повторный install безопасен
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

    def test_user_apply_after_deadline_changes_nothing(self):
        world0, sp0 = self.world(), self.sp()
        r = self.run_u("apply", FAKE_NOW=str(DEADLINE_USER))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("срок истёк", self.log())
        self.assertEqual(self.sp(), sp0)          # вызовов set-property (в т.ч. --user set-property) нет
        self.assertEqual(self.world(), world0)    # и значения свойств не изменились

    def test_user_nochange_check_can_go_red(self):
        # контроль «от обратного»: исправленная проверка «ничего не менялось» умеет падать
        world0, sp0 = self.world(), self.sp()
        self.run_u("apply")
        with self.assertRaises(AssertionError):
            self.assertEqual(self.sp(), sp0)      # появились вызовы --user set-property
        with self.assertRaises(AssertionError):
            self.assertEqual(self.world(), world0)

    def test_user_install_restore_before_keep_and_checked(self):
        r = self.run_u("install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.calls()
        i_r = next(i for i, c in enumerate(calls) if "enable" in c and "hw-site-priority-restore.timer" in c)
        i_k = next(i for i, c in enumerate(calls) if "enable" in c and "hw-site-priority-keep.timer" in c)
        self.assertLess(i_r, i_k)   # restore-таймер включается раньше keep

    def test_user_install_restore_enable_failure_no_keep_no_apply(self):
        r = self.run_u("install", FAKE_ENABLE_FAIL="hw-site-priority-restore.timer")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL", self.log())
        self.assertNotIn("hw-site-priority-keep.timer", self.active())   # keep не включён
        self.assertNotIn("hw-site-priority-restore.timer", self.active())
        self.assertFalse(self.sp())                                      # apply не запускался

    def test_user_install_restore_timer_not_active_no_keep_no_apply(self):
        r = self.run_u("install", FAKE_ISACTIVE_FAIL="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("не активен", self.log())
        self.assertNotIn("hw-site-priority-keep.timer", self.active())
        self.assertFalse(self.sp())

    def test_user_restore_failure_keeps_restore_timer(self):
        self.run_u("install")
        r = self.run_u("restore", FAKE_SETPROP_FAIL="docker-bbb222.scope")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL", self.log())
        self.assertNotIn("hw-site-priority-keep.timer", self.active())     # keep остановлен первым
        self.assertIn("hw-site-priority-restore.timer", self.active())     # restore-таймер остался для повтора

    def test_user_restore_stop_keep_first_disable_restore_last(self):
        self.run_u("install")
        n0 = len(self.calls())
        self.run_u("restore")
        calls = self.calls()[n0:]
        i_keep_stop = next(i for i, c in enumerate(calls) if "stop" in c and "hw-site-priority-keep.timer" in c)
        i_restore_dis = next(i for i, c in enumerate(calls) if "disable" in c and "hw-site-priority-restore.timer" in c)
        sps = [i for i, c in enumerate(calls) if "set-property" in c]
        self.assertTrue(sps)
        self.assertLess(i_keep_stop, min(sps))       # keep заглушен до возврата значений
        self.assertGreater(i_restore_dis, max(sps))  # restore-таймер снят только после успешного обратного чтения

    def test_user_lock_busy_fails_without_changes(self):
        lock = self.home / ".local/share/hw-site-priority/lock"
        lock.parent.mkdir(parents=True, exist_ok=True)   # иначе flock-держатель умрёт до создания пути скриптом
        for cmd in ("apply", "restore", "install"):
            with self.subTest(cmd=cmd):
                holder = subprocess.Popen(["flock", str(lock), "-c", "sleep 3"])
                try:
                    r = self.run_u(cmd, FAKE_LOCK_WAIT="1")
                finally:
                    holder.wait()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("замок", self.log())
        self.assertFalse(self.sp())

    def test_user_apply_rechecks_deadline_after_lock(self):
        # apply, начатый до срока и задержавшийся замком, не пишет приоритет после restore
        counter = self.d / "datecalls"; counter.write_text("0")
        fakedate = self.bin / "fakedate"
        fakedate.write_text("#!/usr/bin/env bash\n"
                            f'n=$(cat "{counter}"); echo $((n+1)) > "{counter}"\n'
                            f'if [ "$n" -eq 0 ]; then echo {BEFORE_DEADLINE}; else echo {DEADLINE_USER + 1}; fi\n')
        fakedate.chmod(0o755)
        lock = self.home / ".local/share/hw-site-priority/lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(["flock", str(lock), "-c", "sleep 2"])
        try:
            r = self.run_u("apply", FAKE_NOW="", FAKE_DATE=str(fakedate), FAKE_LOCK_WAIT="30")
        finally:
            holder.wait()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("срок истёк", self.log())   # срок проверен повторно уже под замком
        self.assertFalse(self.sp())

    def test_user_status_changes_nothing(self):
        self.run_u("apply")
        world0, sp0 = self.world(), self.sp()
        r = self.run_u("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CPUWeight=1000", r.stdout)
        self.assertIn("hw-site-priority-keep.timer", r.stdout)
        self.assertEqual(self.sp(), sp0)          # ничего не меняет
        self.assertEqual(self.world(), world0)

    def test_user_docker_hang_bounded_with_warn(self):
        # БЛОКЕР: зависший docker inspect ограничен пределом, WARN в журнал, код ошибки — замок не держится вечно
        t0 = time.monotonic()
        r = self.run_u("apply", FAKE_TIMEOUT="1", FAKE_DOCKER_HANG="rufo-live-db",
                       FAKE_LOCK_WAIT="10", FAKE_SLEEP="10")
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timeout", self.log())
        self.assertIn("rufo-live-db", self.log())
        self.assertLess(elapsed, 20, "вызов docker не ограничен по времени")
        self.assertEqual(self.prop("docker-aaa111.scope", "CPUWeight"), "1000")  # остальные обработаны

    def test_user_systemctl_hang_bounded_with_warn(self):
        t0 = time.monotonic()
        r = self.run_u("apply", FAKE_TIMEOUT="1", FAKE_SC_HANG="show -p MemoryLow --value user.slice",
                       FAKE_LOCK_WAIT="10", FAKE_SLEEP="10")
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timeout", self.log())
        self.assertLess(elapsed, 20, "вызов systemctl не ограничен по времени")

    def test_user_restore_stops_keep_service_before_lock(self):
        # остановка keep.service до замка убивает зависший apply и освобождает замок
        lock = self.home / ".local/share/hw-site-priority/lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        (self.d / "active" / "hw-site-priority-keep.timer").touch()
        (self.d / "active" / "hw-site-priority-keep.service").touch()
        holder = subprocess.Popen(["flock", str(lock), "-c", "sleep 3"])
        try:
            r = self.run_u("restore", FAKE_LOCK_WAIT="1")
        finally:
            holder.wait()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("замок", self.log())
        calls = self.calls()
        self.assertIn("--user stop hw-site-priority-keep.service", calls)
        self.assertIn("--user stop hw-site-priority-keep.timer", calls)
        self.assertFalse(self.sp())          # до замка значения не трогали

    def test_user_restore_write_failure_with_later_inspect_failure(self):
        self.assertEqual(self.run_u("install").returncode, 0)
        (self.d / "docker.log").write_text("")
        dc = self.d / "docker"
        dc.write_text(FAKE_DOCKER.replace('case "$1" in', 'if [ "${4:-}" = rufo-live-app ] && [ "$(grep -c rufo-live-app "$FAKE_DIR/docker.log")" -gt 2 ]; then exit 1; fi\ncase "$1" in'))
        r = self.run_u("restore", FAKE_SETPROP_FAIL="docker-aaa111.scope")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(self.installed.with_name("disabled").exists())
        self.assertIn("hw-site-priority-restore.timer", self.active())
        self.assertNotIn("OK restore", r.stdout)

    def test_user_units_have_finite_timeout_start_sec(self):
        self.run_u("install")
        ud = self.home / ".config/systemd/user"
        keep = (ud / "hw-site-priority-keep.service").read_text()
        m = re.search(r"^TimeoutStartSec=(\d+)$", keep, re.M)
        self.assertIsNotNone(m, keep)
        for name in SITE:
            self.assertEqual((self.d / "docker.log").read_text().count(name), 1, name)
        timeout = int(re.search(r"^HW_TIMEOUT=(\d+)$", (OPS / "user-priority.sh").read_text(), re.M)[1])
        self.assertLess(40 * (timeout + 2), int(m.group(1)))
        self.assertLess(int(m.group(1)), 300)      # меньше периода keep-таймера (5 минут)
        rest = (ud / "hw-site-priority-restore.service").read_text()
        m2 = re.search(r"^TimeoutStartSec=(\d+)$", rest, re.M)
        self.assertIsNotNone(m2, rest)
        self.assertLess(int(m2.group(1)), 86400)   # конечный, с запасом

    def test_user_restore_marks_off_and_late_apply_changes_nothing(self):
        self.run_u("apply")
        r = self.run_u("restore")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mark = self.home / ".local/share/hw-site-priority/disabled"
        self.assertTrue(mark.exists())                  # метка «выключено» оставлена
        world0, sp0 = self.world(), self.sp()
        r = self.run_u("apply")                         # apply, дошедший до замка после restore
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("выключено", self.log())
        self.assertEqual(self.sp(), sp0)                # ничего не меняет
        self.assertEqual(self.world(), world0)

    def test_user_install_clears_off_marker(self):
        mark = self.home / ".local/share/hw-site-priority/disabled"
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("")
        r = self.run_u("apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.sp())                     # до install метка держит apply
        r = self.run_u("install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(mark.exists())                 # install снимает метку под замком
        self.assertEqual(self.prop("docker-aaa111.scope", "CPUWeight"), "1000")  # и снова применяет

    def test_user_restore_failure_leaves_no_off_marker(self):
        self.run_u("install")
        r = self.run_u("restore", FAKE_SETPROP_FAIL="docker-bbb222.scope")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse((self.home / ".local/share/hw-site-priority/disabled").exists())
        self.assertIn("hw-site-priority-restore.timer", self.active())

    def test_user_status_shows_off_marker(self):
        self.assertIn("выключено: нет", self.run_u("status").stdout)
        self.run_u("apply")
        self.run_u("restore")
        r = self.run_u("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("выключено: есть", r.stdout)

    def test_user_restore_marker_write_failure_keeps_restore_timer(self):
        # метка не записалась — это сбой restore: OK не объявляем, restore-таймер остаётся для повтора
        self.run_u("install")
        (self.home / ".local/share/hw-site-priority/disabled").mkdir()   # запись метки сорвётся
        r = self.run_u("restore")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL", self.log())
        self.assertNotIn("OK restore", self.log())
        self.assertIn("hw-site-priority-restore.timer", self.active())

    def test_user_off_marker_path_is_replaceable(self):
        # путь метки подменяем для тестов: restore/apply/install/status работают с заданным файлом
        custom = self.d / "custom-disabled"
        r = self.run_u("restore", FAKE_OFF_MARK=str(custom))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(custom.exists())
        self.assertFalse((self.home / ".local/share/hw-site-priority/disabled").exists())
        world0, sp0 = self.world(), self.sp()
        r = self.run_u("apply", FAKE_OFF_MARK=str(custom))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.sp(), self.world()), (sp0, world0))
        self.assertIn("выключено: есть", self.run_u("status", FAKE_OFF_MARK=str(custom)).stdout)
        r = self.run_u("install", FAKE_OFF_MARK=str(custom))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(custom.exists())
        self.assertEqual(self.prop("docker-aaa111.scope", "CPUWeight"), "1000")

    def test_user_restore_keep_stop_timeout_is_error(self):
        # истёкший предел остановки keep — сбой restore: OK нет, метки нет, restore-таймер остаётся
        self.run_u("install")
        r = self.run_u("restore", FAKE_TIMEOUT="1", FAKE_SLEEP="10",
                       FAKE_SC_HANG="stop hw-site-priority-keep.service")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timeout", self.log())
        self.assertNotIn("OK restore", self.log())
        self.assertFalse((self.home / ".local/share/hw-site-priority/disabled").exists())
        self.assertIn("hw-site-priority-restore.timer", self.active())

    def test_user_install_marker_removal_failure_aborts(self):
        # метка не снимается — install не включает таймеры и не делает вид, что приоритет применён
        (self.home / ".local/share/hw-site-priority/disabled").mkdir(parents=True)
        r = self.run_u("install")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL", self.log())
        self.assertEqual(self.active(), [])          # ни один таймер не включён
        self.assertFalse(self.sp())                  # apply не запускался

    def test_user_unknown_command_rc2(self):
        self.assertEqual(self.run_u("bogus").returncode, 2)
        self.assertEqual(self.run_u().returncode, 2)


if __name__ == "__main__":
    unittest.main()
