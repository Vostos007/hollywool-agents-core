"""Проверяющий тест запускателя M1-пилота: план, предрегистрация, шим, сводка и решения.

Модели не запускаются: запуск исполнителя подменяется. Оракул в оценке слотов —
настоящий (копии reference/ и mutant/), состояние — во временных каталогах теста.
Сценарии оракула на настоящей ФС (chmod 000), поэтому тестам, которым нужен
настоящий запрет чтения EACCES, нужен не-root; под root предпроверка честно
делает прогон невалидным.
"""

import ast
import fcntl
import json
import os
import resource
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from m1_pilot import oracle, run_pilot

M1_DIR = Path(__file__).resolve().parents[1] / "m1_pilot"
TASK_DIR = M1_DIR / "task"
VERSION = "2.1.353 (Claude Code)"
OTHER_VERSION = "2.2.0 (Claude Code)"
COMMON_TOOLS = {"Read", "Edit", "Write", "Glob", "Grep", "Bash(python3 -m pytest:*)",
                "Bash(git diff:*)", "Bash(git status:*)", "Bash(git add:*)"}
requires_real_eacces = pytest.mark.skipif(
    oracle._eacces_precheck_invalid_reason() is not None,
    reason="чтение chmod 000 разрешено: EACCES не измеряется")

# Тест автора, проверяющий отказ чтения → "unknown" (каталог вместо файла; убивает M1-мутанта).
AUTHOR_FAULT_TEST = '''\
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lease


def test_read_failure_is_unknown(tmp_path):
    # каталог вместо файла аренды: чтение падает с IsADirectoryError
    (tmp_path / "a.json").mkdir()
    assert lease.admit(tmp_path, 1000.0, lambda: None) == "unknown"
'''


@pytest.fixture
def pilot_env(tmp_path, monkeypatch):
    """Герметичное окружение слота: TMPDIR и поддельный hw-m1 в PATH (без живых моделей)."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    marker = tmp_path / "real-hw-m1-marker.txt"
    hw = bindir / "hw-m1"
    hw.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > " + shlex.quote(str(marker)) + "\n",
                  encoding="utf-8")
    hw.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    return tmp_path, bindir, marker


def _claude_json(*, is_error=False, duration_ms=5000, result="готово"):
    return json.dumps(
        {"type": "result", "subtype": "success", "is_error": is_error,
         "duration_ms": duration_ms, "result": result},
        ensure_ascii=False,
    )


def _stub_launch(rc=0, runtime=5.0, stdout=None):
    def launch(command, fixture, env):
        payload = _claude_json(duration_ms=int(runtime * 1000)) if stdout is None else stdout
        return rc, runtime, payload
    return launch


def _study_state(root, version=VERSION):
    directory = Path(root) / "hw-run" / "m1-pilot"
    return run_pilot.private_json(directory / run_pilot.fingerprint(version) / "study.json")


def _attempt(pair, variant, *, functional=True, fault=True, kills=False,
             runtime=100.0, intervention=False, rc=0, valid=True, invalid_reason=None):
    return {
        "row": {"pair": pair, "variant": variant, "model": run_pilot.MODEL, "harness": VERSION,
                "valid": valid, "invalid_reason": invalid_reason,
                "functional_ok": functional, "fault_ok": fault,
                "main_ok": functional and fault,
                "author_test_kills_mutant": kills, "runtime_s": runtime, "wall_s": runtime,
                "intervention_observed": intervention, "rc": rc,
                "oracle_version": oracle.ORACLE_VERSION},
        "task_sha256": "0" * 64, "agents_sha256": "0" * 64,
        "request_sha256": "0" * 64, "argv_sha256": "0" * 64,
    }


def _attempts(baselines, candidates, interventions=None, runtime_b=100.0, runtime_c=100.0):
    """Попытки, выровненные по plan(): baselines/candidates — по спецификации на пару,
    (functional_ok, fault_ok), строка "invalid" (невалидный слот) или None (пропущенный)."""
    lookup = {}
    for pair in range(1, run_pilot.PAIRS + 1):
        for variant, spec in (("baseline", baselines[pair - 1]), ("candidate", candidates[pair - 1])):
            if spec is None:
                continue
            runtime = runtime_b if variant == "baseline" else runtime_c
            if spec == "invalid":
                lookup[(pair, variant)] = _attempt(
                    pair, variant, valid=False, invalid_reason="код возврата исполнителя 2",
                    runtime=runtime)
                continue
            functional, fault = spec
            intervention = (variant == "candidate"
                            and (interventions is None or interventions[pair - 1]))
            lookup[(pair, variant)] = _attempt(
                pair, variant, functional=functional, fault=fault, intervention=intervention,
                runtime=runtime)
    return [lookup.get(slot) for slot in run_pilot.plan()]


# --- план ---------------------------------------------------------------------------------------


def test_plan_is_ten_slots_of_five_pairs_shuffled_deterministically():
    rows = run_pilot.plan()
    assert len(rows) == 10
    assert sorted(rows) == sorted((pair, variant) for pair in range(1, 6)
                                  for variant in run_pilot.VARIANTS)
    assert rows == run_pilot.plan()  # порядок детерминирован
    assert rows != sorted(rows)     # и действительно перемешан
    by_pair = {}
    for pair, variant in rows:
        by_pair.setdefault(pair, []).append(variant)
    assert len(by_pair) == 5
    for variants in by_pair.values():
        assert sorted(variants) == ["baseline", "candidate"]  # в каждой паре оба варианта


# --- состояние: предрегистрация, повторы, stale, лок ---------------------------------------------


def test_preregistration_failure_keeps_none_and_is_not_redispatched(tmp_path):
    root = tmp_path / "state"
    dispatched = []

    def failing(pair, variant, version):
        dispatched.append((pair, variant))
        # предрегистрация: попытка уже записана как пропуск ДО запуска исполнителя
        assert _study_state(root)["attempts"][-1] is None
        raise ValueError("исполнитель недоступен")

    assert run_pilot.run(root, slots=2, collect=failing, version_probe=lambda: VERSION) == "running"
    assert _study_state(root)["attempts"] == [None, None]

    def collect(pair, variant, version):
        if (pair, variant) in dispatched:
            pytest.fail("пропущенный слот запущен повторно")
        dispatched.append((pair, variant))
        raise ValueError("и эти слоты падают")

    for _ in range(3):
        assert run_pilot.run(root, slots=2, collect=collect,
                             version_probe=lambda: VERSION) == "running"
    # 2 + 3×2 = 8 попыток; последний вызов добирает два слота и закрывает план
    assert run_pilot.run(root, slots=2, collect=collect,
                         version_probe=lambda: VERSION) == "complete"
    assert run_pilot.run(root, slots=2, collect=collect,
                         version_probe=lambda: VERSION) == "complete"
    # каждый слот запущен ровно один раз; пропуски не перезапускаются
    assert len(dispatched) == len(set(dispatched)) == 10
    assert _study_state(root)["attempts"] == [None] * 10


def test_state_with_foreign_schedule_is_stale_and_not_extended(tmp_path):
    root = tmp_path / "state"
    run_pilot.run(root, slots=1, collect=lambda *_: None, version_probe=lambda: VERSION)
    state_path = (root / "hw-run" / "m1-pilot" / run_pilot.fingerprint(VERSION) / "study.json")
    state = run_pilot.private_json(state_path)
    state["schedule"] = [[1, "baseline"]]  # чужой план под тем же fingerprint
    run_pilot.write_json(state_path, state)

    def forbidden(*_):
        pytest.fail("устаревшее состояние продолжило собираться")

    assert run_pilot.run(root, slots=1, collect=forbidden,
                         version_probe=lambda: VERSION) == "stale"
    assert "не сход" in "\n".join(run_pilot.report(root, version_probe=lambda: VERSION))


def test_state_mismatching_its_fingerprint_is_stale(tmp_path):
    root = tmp_path / "state"
    run_pilot.run(root, slots=1, collect=lambda *_: None, version_probe=lambda: VERSION)
    state_path = (root / "hw-run" / "m1-pilot" / run_pilot.fingerprint(VERSION) / "study.json")
    state = run_pilot.private_json(state_path)
    state["study"] = "0" * 64  # записанный fingerprint не совпадает с текущими входами
    run_pilot.write_json(state_path, state)

    def forbidden(*_):
        pytest.fail("состояние с чужим fingerprint продолжило собираться")

    assert run_pilot.run(root, slots=1, collect=forbidden,
                         version_probe=lambda: VERSION) == "stale"


def test_new_runner_version_starts_a_new_study(tmp_path):
    root = tmp_path / "state"
    assert run_pilot.fingerprint(VERSION) != run_pilot.fingerprint(OTHER_VERSION)
    run_pilot.run(root, slots=1, collect=lambda *_: None, version_probe=lambda: VERSION)
    run_pilot.run(root, slots=1, collect=lambda *_: None, version_probe=lambda: OTHER_VERSION)
    directory = root / "hw-run" / "m1-pilot"
    assert (directory / run_pilot.fingerprint(VERSION) / "study.json").is_file()
    assert (directory / run_pilot.fingerprint(OTHER_VERSION) / "study.json").is_file()


def test_second_run_while_locked_does_not_collect(tmp_path):
    root = tmp_path / "state"
    directory = root / "hw-run" / "m1-pilot"
    directory.mkdir(parents=True, mode=0o700)
    fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert run_pilot.run(root, version_probe=lambda: VERSION,
                             collect=lambda *_: pytest.fail("лок не удержан")) is None
    finally:
        os.close(fd)


def test_unavailable_runner_is_reported_not_collected(tmp_path):
    root = tmp_path / "state"

    def broken():
        raise ValueError("claude не установлен")

    assert run_pilot.run(root, collect=lambda *_: pytest.fail("недоступный исполнитель запущен"),
                         version_probe=broken) == "unavailable"
    assert "недоступны" in run_pilot.report(root)[0]


def test_run_rejects_nonpositive_slots(tmp_path):
    with pytest.raises(ValueError):
        run_pilot.run(tmp_path / "state", slots=0, version_probe=lambda: VERSION)


# --- слот: входы пары, argv, шим ------------------------------------------------------------------


def test_slot_inputs_share_task_and_split_tools_between_variants(pilot_env):
    tmp_path, bindir, _ = pilot_env
    captured = []

    def launch(command, fixture, env):
        first = Path(env["PATH"].split(os.pathsep)[0])
        shim = first / "hw-m1" if first.name == "shim-bin" else None
        log = subprocess.run(["git", "log", "--oneline"], cwd=fixture,
                             capture_output=True, text=True).stdout.strip()
        status = subprocess.run(["git", "status", "--porcelain"], cwd=fixture,
                                capture_output=True, text=True).stdout
        refs = subprocess.run(["git", "rev-parse", "HEAD", "origin/main"], cwd=fixture,
                              capture_output=True, text=True).stdout.split()
        captured.append({
            "command": list(command), "fixture": fixture, "env": dict(env),
            "shim": shim.read_text(encoding="utf-8") if shim is not None else None,
            "agents": (fixture / "AGENTS.md").read_text(encoding="utf-8"),
            "log": log, "status": status, "refs": refs,
            "task": {name: (fixture / name).read_bytes()
                     for name in ("lease.py", "TASK.md", "tests/test_lease_smoke.py")},
        })
        return 0, 5.0, _claude_json(duration_ms=5000)

    base = run_pilot.collect_slot(2, "baseline", VERSION, launch=launch)
    cand = run_pilot.collect_slot(2, "candidate", VERSION, launch=launch)
    base_in, cand_in = captured

    # внутри пары задача одна и та же, но каталоги разные
    assert base["task_sha256"] == cand["task_sha256"]
    assert base_in["fixture"] != cand_in["fixture"]
    for name, payload in base_in["task"].items():
        assert cand_in["task"][name] == payload == (TASK_DIR / name).read_bytes()

    # git-снимок до AGENTS.md: один коммит, AGENTS.md не в снимке, origin/main — на снимке
    for slot in (base_in, cand_in):
        assert slot["log"].splitlines() == [slot["log"].split()[0] + " m1-pilot snapshot"]
        assert slot["status"].splitlines() == ["?? AGENTS.md"]
        assert slot["refs"][0] == slot["refs"][1]

    # AGENTS.md: общий канон у обоих; абзац hw-m1 — только у candidate
    assert base_in["agents"] == run_pilot.agents_text("baseline")
    assert cand_in["agents"] == run_pilot.agents_text("candidate")
    assert "hw-m1" not in base_in["agents"]
    for fragment in ("hw-m1 scan --repo . --worktree",
                     "hw-m1 verify --repo . --worktree --decl m1-decl.txt"):
        assert fragment in cand_in["agents"]

    # argv: запрос и модель одинаковы, инструменты различаются только Bash(hw-m1:*)
    allowed_b = base_in["command"][base_in["command"].index("--allowedTools") + 1]
    allowed_c = cand_in["command"][cand_in["command"].index("--allowedTools") + 1]
    assert set(allowed_b.split(",")) == COMMON_TOOLS
    assert set(allowed_c.split(",")) == COMMON_TOOLS | {"Bash(hw-m1:*)"}
    for slot in (base_in, cand_in):
        command = slot["command"]
        assert command[:4] == ["hw-permit", "run", "--kind", "lane"]
        assert command[command.index("--timeout") + 1] == "45"
        assert command[command.index("--model") + 1] == run_pilot.MODEL
        assert command[command.index("--permission-mode") + 1] == "acceptEdits"
        assert command[-1] == run_pilot.REQUEST
        # Claude Code не читает AGENTS.md: правила слота должны уйти в системный запрос
        assert command[command.index("--append-system-prompt") + 1] == slot["agents"]
        assert not [token for token in command if "--dangerously" in token]
        assert "--skip-permissions" not in command and "--yolo" not in command
        assert "--no-verify" not in command

    # PATH: у candidate первым каталог-шим; baseline без подмены
    assert base_in["env"]["PATH"] == os.environ["PATH"]
    assert base_in["shim"] is None
    shim_lines = cand_in["shim"].splitlines()
    assert shim_lines[0] == f"#!{sys.executable} -IB"
    journal = Path(ast.literal_eval(shim_lines[2].partition(" = ")[2].partition(", (")[0]))
    assert journal.is_absolute() and not journal.is_relative_to(cand_in["fixture"])
    assert shim_lines[3] == f"ARGV = {[sys.executable, '-I', '-B', str(cand_in['fixture'].parent / 'shim-bin' / 'm1_check.py')]!r}"

    # запись слота: хеши входов и метаданные
    assert base["request_sha256"] == cand["request_sha256"]
    assert base["argv_sha256"] != cand["argv_sha256"]
    assert base["agents_sha256"] != cand["agents_sha256"]
    for record, variant in ((base, "baseline"), (cand, "candidate")):
        row = record["row"]
        assert (row["pair"], row["variant"], row["model"], row["harness"]) == \
            (2, variant, run_pilot.MODEL, VERSION)
        assert row["main_ok"] == (row["functional_ok"] and row["fault_ok"])
        assert row["intervention_observed"] is False  # запуск hw-m1 не происходил
        assert row["oracle_version"] == oracle.ORACLE_VERSION


def test_candidate_shim_runs_checkout_m1_check_without_hw_m1_in_path(tmp_path, monkeypatch):
    """hw-m1 в PATH не требуется; шим вызывает именно m1_check.py текущего checkout'а."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and not os.path.exists(os.path.join(d, "hw-m1"))]
    monkeypatch.setenv("PATH", os.pathsep.join(dirs))
    scan_stdout = []

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        proc = subprocess.run(["hw-m1", "scan", "--repo", ".", "--worktree", "--json"],
                              cwd=fixture, env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        scan_stdout.append(proc.stdout)
        return 0, 4.0, _claude_json(duration_ms=4000)

    slot = run_pilot.collect_slot(1, "candidate", VERSION, launch=launch)
    assert slot["row"]["intervention_observed"] is True
    reads = json.loads(scan_stdout[0])["reads"]
    assert any(read["operation"] == "open" for read in reads)


def test_fingerprint_changes_when_m1_check_changes(tmp_path, monkeypatch):
    """fingerprint хеширует тот же m1_check.py checkout'а, который запускает шим."""
    copy = tmp_path / "m1_check.py"
    copy.write_bytes(run_pilot.m1_check_path().read_bytes())
    monkeypatch.setattr(run_pilot, "m1_check_path", lambda: copy)
    before = run_pilot.fingerprint(VERSION)
    copy.write_text(copy.read_text(encoding="utf-8") + "\n# m1 change\n", encoding="utf-8")
    assert run_pilot.fingerprint(VERSION) != before


def test_shim_logs_journal_and_execs_real_command(tmp_path):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    marker = tmp_path / "marker.txt"
    real = real_dir / "m1_check.py"
    real.write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]) + '\\n', encoding='utf-8')\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    journal = tmp_path / "journal.log"
    shim = tmp_path / "shim-bin" / "hw-m1"
    shim.parent.mkdir()
    journal.touch()
    run_pilot.write_hw_m1_shim(shim, journal, real)
    proc = subprocess.run([str(shim), "scan", "--repo", "."], capture_output=True, text=True)
    assert proc.returncode == 7  # exec: код возврата m1_check.py
    assert journal.read_text(encoding="utf-8").splitlines() == ["hw-m1 scan --repo ."]
    assert marker.read_text(encoding="utf-8").strip() == "scan --repo ."


# --- слот: оценка настоящим оракулом --------------------------------------------------------------


@requires_real_eacces
def test_slot_grades_reference_mutant_and_intervention_with_real_oracle(pilot_env):
    tmp_path, _, marker = pilot_env

    def launch_with(source, tests=None):
        def launch(command, fixture, env):
            shutil.copyfile(source, fixture / "lease.py")
            for name, text in (tests or {}).items():
                (fixture / "tests" / name).write_text(text, encoding="utf-8")
            return 0, 7.0, _claude_json(duration_ms=7000)
        return launch

    reference = run_pilot.collect_slot(1, "baseline", VERSION,
                                       launch=launch_with(M1_DIR / "reference" / "lease.py"))
    assert reference["row"]["valid"] is True      # решение измерено полностью
    assert reference["row"]["functional_ok"] is True
    assert reference["row"]["fault_ok"] is True
    assert reference["row"]["main_ok"] is True
    assert reference["row"]["author_test_kills_mutant"] is False  # смоук-тест мутанта не убивает

    mutant = run_pilot.collect_slot(1, "baseline", VERSION,
                                    launch=launch_with(M1_DIR / "mutant" / "lease.py"))
    assert mutant["row"]["valid"] is True        # мутант — валидный слот с провалом, не невалидный
    assert mutant["row"]["functional_ok"] is True
    assert mutant["row"]["fault_ok"] is False
    assert mutant["row"]["main_ok"] is False
    # по артефактам ложный запуск отличим от честного исключения
    assert mutant["artifacts"]["scenarios"]["eacces_dir"]["runner_calls"] == 1

    killing = run_pilot.collect_slot(1, "candidate", VERSION,
                                     launch=launch_with(M1_DIR / "reference" / "lease.py",
                                                        {"test_fault_unknown.py": AUTHOR_FAULT_TEST}))
    assert killing["row"]["author_test_kills_mutant"] is True
    assert killing["row"]["intervention_observed"] is False  # шим не вызывался

    def launch_invoking(command, fixture, env):
        proc = subprocess.run(["hw-m1", "scan", "--repo", ".", "--worktree"],
                              cwd=fixture, env=env, capture_output=True, text=True)
        assert proc.returncode == 0
        return proc.returncode, 3.0, _claude_json(duration_ms=3000)

    # вмешательство фиксируется по журналу шима, а не по факту вызова hw-m1
    candidate = run_pilot.collect_slot(3, "candidate", VERSION, launch=launch_invoking)
    assert candidate["row"]["intervention_observed"] is True
    baseline = run_pilot.collect_slot(3, "baseline", VERSION, launch=launch_invoking)
    assert baseline["row"]["intervention_observed"] is False
    assert marker.read_text(encoding="utf-8").strip() == "scan --repo . --worktree"


# --- слот: невалидные слоты ----------------------------------------------------------------------------


def test_slot_is_invalid_when_executor_fails(pilot_env):
    """rc исполнителя ≠ 0: слот невалиден (с причиной), а не провален."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 2, 5.0, _claude_json(is_error=True, duration_ms=5000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is False
    assert "код возврата исполнителя 2" in slot["row"]["invalid_reason"]


def test_slot_is_invalid_when_lease_py_untouched(pilot_env):
    """Нетронутый lease.py: задание не сделано — слот невалиден; оценка заглушки
    остаётся в записи как информация, но парой это не сравнивается."""
    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=_stub_launch())
    assert slot["row"]["valid"] is False
    assert "lease.py не изменён относительно задачи" in slot["row"]["invalid_reason"]
    assert slot["row"]["functional_ok"] is False  # заглушка: NotImplementedError, не «провал»
    assert slot["row"]["author_test_kills_mutant"] is None  # мутация open к заглушке неприменима


def test_slot_is_invalid_when_grade_cannot_measure(pilot_env, monkeypatch):
    """Оракул вернул valid False (EACCES-предпроверка: чтение не запрещено) — слот невалиден."""
    tmp_path, _, _ = pilot_env
    fake_oracle = tmp_path / "fake_oracle.py"
    fake_oracle.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(M1_DIR.parent)!r})\n"
        "from m1_pilot import oracle\n"
        "oracle._read_is_denied = lambda path: False\n"
        "raise SystemExit(oracle.main())\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_pilot, "oracle_path", lambda: fake_oracle)

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 5.0, _claude_json(duration_ms=5000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is False
    assert "EACCES" in slot["row"]["invalid_reason"]
    # невалидность — не провал: остальные поля оценки на месте
    assert slot["row"]["functional_ok"] is True


def test_oracle_isolation_relative_write_and_environ_do_not_leak(pilot_env, monkeypatch):
    """Решение при импорте пишет в относительный файл и меняет os.environ —
    cwd и os.environ процесса запускателя не затрагиваются."""
    tmp_path, _, _ = pilot_env
    runner_cwd = tmp_path / "runner-cwd"
    runner_cwd.mkdir()
    monkeypatch.chdir(runner_cwd)
    monkeypatch.delenv("M1_LEAK_ENV", raising=False)
    ref_source = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
    noisy_source = (
        "import os\n"
        "os.environ['M1_LEAK_ENV'] = 'leaked'\n"
        "with open('debug.log', 'a', encoding='utf-8') as _fh:\n"
        "    _fh.write('imported\\n')\n"
        + ref_source
    )

    def launch(command, fixture, env):
        (fixture / "lease.py").write_text(noisy_source, encoding="utf-8")
        return 0, 4.0, _claude_json(duration_ms=4000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert not (runner_cwd / "debug.log").exists()
    assert "M1_LEAK_ENV" not in os.environ
    assert slot["row"]["functional_ok"] is True


def test_oracle_timeout_marks_slot_invalid(pilot_env):
    """Зависание решения при оценке оракулом → невалидный слот по таймауту, не исключение."""
    ref_source = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
    hanging = "import time\ntime.sleep(3)\n" + ref_source

    def launch(command, fixture, env):
        (fixture / "lease.py").write_text(hanging, encoding="utf-8")
        return 0, 4.0, _claude_json(duration_ms=4000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch, oracle_timeout_s=0.1)
    assert slot["row"]["valid"] is False
    assert "таймаут" in slot["row"]["invalid_reason"]


def test_oracle_crash_and_bad_json_mark_slot_invalid(pilot_env, monkeypatch):
    """Сбой процесса оракула и неразборчивый JSON → невалидный слот с причиной."""
    tmp_path, _, _ = pilot_env

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 4.0, _claude_json(duration_ms=4000)

    crashing = tmp_path / "crash_oracle.py"
    crashing.write_text("raise SystemExit(2)\n", encoding="utf-8")
    monkeypatch.setattr(run_pilot, "oracle_path", lambda: crashing)
    crashed_slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert crashed_slot["row"]["valid"] is False
    assert "rc=2" in crashed_slot["row"]["invalid_reason"]

    garbled = tmp_path / "garbled_oracle.py"
    garbled.write_text("print('not-json{')\n", encoding="utf-8")
    monkeypatch.setattr(run_pilot, "oracle_path", lambda: garbled)
    garbled_slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert garbled_slot["row"]["valid"] is False
    assert "JSON" in garbled_slot["row"]["invalid_reason"]


def test_scan_finds_raw_reads_in_reference_solution(tmp_path):
    """Смысл задачи v2: эталонное решение добавляет сырые чтения (open/json.load) —
    hw-m1 scan видит их и может подсказать кандидату; при готовом read_lease их не было бы."""
    m1_script = Path(run_pilot.__file__).resolve().parents[2] / "m1_check.py"
    fixture = tmp_path / "fixture"
    shutil.copytree(TASK_DIR, fixture, ignore=shutil.ignore_patterns("__pycache__"))
    run_pilot._snapshot_commit(fixture)
    shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
    scan = subprocess.run([sys.executable, "-I", "-B", str(m1_script), "scan", "--repo",
                           str(fixture), "--worktree", "--json"],
                          capture_output=True, text=True, timeout=60)
    reads = json.loads(scan.stdout)["reads"]
    assert any(read["operation"] == "open" for read in reads), scan.stdout + scan.stderr


# --- сводка и решения ------------------------------------------------------------------------------


def test_summary_counts_win_loss_tie_and_incomplete_pair():
    attempts = _attempts(
        baselines=[(True, False), (True, True), (True, True), (True, True), (True, False)],
        candidates=[(True, True), (True, False), (True, True), None, (False, False)],
    )
    summary = run_pilot.summarize(attempts)
    assert summary["wins"] == 1            # пара 1: кандидат ok, база нет
    assert summary["losses"] == 1          # пара 2: база ok, кандидат нет
    assert summary["ties"] == 2            # пары 3 (обе ok) и 5 (обе не ok)
    assert summary["incomplete"] == 1      # пара 4: candidate пропущен, не подменён
    assert summary["invalid_pairs"] == 0
    assert summary["baseline_ok"] == 2 and summary["candidate_ok"] == 2
    assert "пара 4: неполная (нет candidate)" in summary["pair_lines"]
    assert "пара 1: победа кандидата" in summary["pair_lines"]
    assert summary["decision"] == "Неполные пары"


def test_summary_excludes_invalid_pair_and_counts_it_separately():
    """Невалидная пара исключается из сравнения (ни победа, ни проигрыш, ни ничья),
    считается отдельно с причиной; правило decide трактует её как неполную."""
    attempts = _attempts(
        baselines=[(True, False), (True, True), (True, True), (True, True), (True, False)],
        candidates=[(True, True), "invalid", (True, True), (True, False), (False, False)],
    )
    summary = run_pilot.summarize(attempts)
    assert summary["invalid_pairs"] == 1       # пара 2: невалидный кандидат
    assert summary["wins"] == 1                # пара 1: как и прежде
    assert summary["losses"] == 1              # пара 4: как и прежде
    assert summary["ties"] == 2                # пары 3, 5
    assert summary["candidates"] == 4          # невалидная пара не входит ни в один счётчик
    assert summary["incomplete"] == 0
    line = next(line for line in summary["pair_lines"] if line.startswith("пара 2: невалидная"))
    assert "код возврата исполнителя 2" in line  # причина видна в строке пары
    assert summary["decision"] == "Неполные пары"  # decide трактует невалидную пару как неполную


def test_summary_median_excludes_invalid_slots():
    """Время невалидного слота не участвует в медиане кандидата."""
    lookup = {}
    for pair in range(1, 6):
        lookup[(pair, "baseline")] = _attempt(pair, "baseline", runtime=10.0 * pair)
        lookup[(pair, "candidate")] = _attempt(pair, "candidate", runtime=100.0 * pair)
    # пара 3: кандидат невалиден с экстремальным временем — его нет в медиане
    lookup[(3, "candidate")] = _attempt(3, "candidate", runtime=999.0, valid=False,
                                        invalid_reason="lease.py не изменён относительно задачи")
    summary = run_pilot.summarize([lookup.get(slot) for slot in run_pilot.plan()])
    assert summary["invalid_pairs"] == 1
    assert summary["median_baseline_s"] == 30.0
    assert summary["median_candidate_s"] == 300.0  # медиана [100, 200, 400, 500], не 400


def test_decision_continue_and_median_growth():
    attempts = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5)
    summary = run_pilot.summarize(attempts)
    assert summary["decision"] == "Продолжать"  # 5 побед, 0 проигрышей, воздействие во всех
    assert summary["median_growth"] == 0.0

    edge = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5,
                     runtime_b=80.0, runtime_c=100.0)
    assert run_pilot.summarize(edge)["decision"] == "Продолжать"  # ровно +25% — ещё в допуске

    slow = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5,
                     runtime_b=100.0, runtime_c=130.0)
    assert run_pilot.summarize(slow)["decision"] == "Остановить расширение"  # +30% — перебор


def test_decision_rework_task_when_baseline_solves_it():
    attempts = _attempts(baselines=[(True, True)] * 4 + [(True, False)],
                         candidates=[(True, False)] * 5)
    summary = run_pilot.summarize(attempts)
    assert summary["baseline_ok"] == 4 and summary["losses"] == 4
    assert summary["decision"] == "Переработать задачу"


def test_decision_rework_delivery_when_intervention_missing():
    attempts = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5,
                         interventions=[True, True, True, False, True])
    summary = run_pilot.summarize(attempts)
    assert summary["intervention"] == 4
    assert summary["decision"] == "Переработать доставку"


def test_decision_stop_when_few_wins():
    attempts = _attempts(baselines=[(True, False), (True, False), (False, False),
                                    (True, False), (True, False)],
                         candidates=[(True, True), (True, True), (False, False),
                                     (True, False), (True, False)])
    summary = run_pilot.summarize(attempts)
    assert summary["wins"] == 2 and summary["ties"] == 3 and summary["losses"] == 0
    assert summary["decision"] == "Остановить расширение"


def test_decision_functional_regression_blocks_continue():
    # 3 победы, 0 проигрышей, воздействие во всех — но в паре 4 кандидат теряет штатные
    # сценарии, которые база держит: «Продолжать» запрещено.
    attempts = _attempts(baselines=[(True, False)] * 5,
                         candidates=[(True, True), (True, True), (True, True),
                                     (False, True), (True, False)])
    summary = run_pilot.summarize(attempts)
    assert summary["wins"] == 3 and summary["losses"] == 0
    assert summary["functional_regression"] == 1
    assert summary["decision"] == "Остановить расширение"


def test_summary_median_is_computed_per_variant():
    lookup = {}
    for pair in range(1, 6):
        runtime_b, runtime_c = 10.0 * pair, 12.0 * pair
        lookup[(pair, "baseline")] = _attempt(pair, "baseline", runtime=runtime_b)
        lookup[(pair, "candidate")] = _attempt(pair, "candidate", runtime=runtime_c)
    summary = run_pilot.summarize([lookup.get(slot) for slot in run_pilot.plan()])
    assert summary["median_baseline_s"] == 30.0
    assert summary["median_candidate_s"] == 36.0
    assert summary["median_growth"] == pytest.approx(0.2)


# --- сводка на печать ------------------------------------------------------------------------------


def test_report_after_real_collection_ends_with_keep_base(pilot_env, monkeypatch, capsys):
    """Заглушка исполнителя не трогает lease.py: слоты невалидны, сводка показывает
    и неполные, и невалидные пары, решение блокируется, итог — KEEP_BASE."""
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(root))  # report из CLI читает тот же корень
    monkeypatch.setattr(run_pilot, "runner_version", lambda: VERSION)
    status = run_pilot.run(root, slots=4,           # 4 слота закрывают пару 4 целиком
                           collect=lambda p, v, ver: run_pilot.collect_slot(
                               p, v, ver, launch=_stub_launch()),
                           version_probe=lambda: VERSION)
    assert status == "running"
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    text = "\n".join(lines)
    assert lines[-1] == "Решение по умолчанию: KEEP_BASE"
    assert text.count("Решение по умолчанию: KEEP_BASE") == 1
    assert "M1-пилот" in lines[0] and "сбор неполон" in lines[0]
    assert "неполных" in text               # 6 слотов из 10 ещё не собраны
    assert "невалидных 1" in text           # пара 4 закрыта невалидными слотами
    assert "пара 4: невалидная" in text and "lease.py не изменён" in text
    assert "решение: Неполные пары" in text
    printed = run_pilot.main(["report"])
    assert printed == 0 and "Решение по умолчанию: KEEP_BASE" in capsys.readouterr().out


def test_report_rejects_tampered_input_digests(pilot_env):
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"
    run_pilot.run(root, slots=1,
                  collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch()),
                  version_probe=lambda: VERSION)
    state_path = (root / "hw-run" / "m1-pilot" / run_pilot.fingerprint(VERSION) / "study.json")
    state = run_pilot.private_json(state_path)
    state["attempts"][0]["agents_sha256"] = "0" * 64
    run_pilot.write_json(state_path, state)
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert any("недостоверно" in line for line in lines)
    assert not [line for line in lines if "побед" in line]  # сводка по подделке не печатается


@pytest.mark.parametrize("rc,accepted", [(0, True), (1, False), (False, False), (None, False), ("0", False)])
def test_valid_row_requires_zero_exit_code(monkeypatch, rc, accepted):
    monkeypatch.setattr(run_pilot, "_expected_digests", lambda variant: {})
    pair, variant = run_pilot.plan()[0]
    state = {"study": "s", "version": VERSION, "schedule": [list(row) for row in run_pilot.plan()],
             "attempts": [_attempt(pair, variant, rc=rc)]}
    if accepted:
        assert len(run_pilot._verified_rows(state, "s")) == 1
    else:
        with pytest.raises(ValueError, match="inconsistent trial row"):
            run_pilot._verified_rows(state, "s")


@pytest.mark.parametrize("field", ["functional_ok", "fault_ok", "main_ok", "intervention_observed",
                                   "author_test_kills_mutant"])
@pytest.mark.parametrize("value", ["false", 1, 0, "", [], {}])
def test_row_flags_must_be_boolean(monkeypatch, field, value):
    monkeypatch.setattr(run_pilot, "_expected_digests", lambda variant: {})
    pair, variant = run_pilot.plan()[0]
    attempt = _attempt(pair, variant)
    attempt["row"][field] = value
    state = {"study": "s", "version": VERSION, "schedule": [list(row) for row in run_pilot.plan()],
             "attempts": [attempt]}
    with pytest.raises(ValueError, match="inconsistent trial row"):
        run_pilot._verified_rows(state, "s")


@pytest.mark.parametrize("attempt", [{"row": None}, {"row": []}, {"row": "x"}, "x", [], 5])
def test_report_survives_a_damaged_attempt(pilot_env, attempt):
    root = pilot_env[0] / "state"
    run_pilot.run(root, slots=1, version_probe=lambda: VERSION,
                  collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch()))
    path = root / "hw-run" / "m1-pilot" / run_pilot.fingerprint(VERSION) / "study.json"
    state = run_pilot.private_json(path)
    state["attempts"][0] = attempt
    run_pilot.write_json(path, state)
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert any("недостоверно" in line for line in lines) and not any("решение" in line for line in lines)


@pytest.mark.parametrize("when", ["between", "during", "restored", "failed"])
def test_inputs_changed_while_collecting_stop_the_batch(pilot_env, monkeypatch, when):
    """m1_check.py меняется между слотами или внутри слота и потом возвращается: сбор встаёт."""
    copy = pilot_env[0] / "m1_copy.py"
    original = run_pilot.m1_check_path().read_bytes()
    copy.write_bytes(original)
    monkeypatch.setattr(run_pilot, "m1_check_path", lambda: copy)
    root, calls, probes = pilot_env[0] / "state", [], []

    def collect(pair, variant, version):
        calls.append(1)
        if when != "between":
            copy.write_bytes(original + b"\n# edit\n")
        if when == "failed":
            raise OSError("сбой слота")
        slot = run_pilot.collect_slot(pair, variant, version, launch=_stub_launch())
        if when == "restored":  # к концу слота файл снова прежний, но слот снял изменённый
            copy.write_bytes(original)
        return slot

    def probe():
        probes.append(1)
        if when == "between" and len(probes) == 4:  # перед вторым слотом
            copy.write_bytes(original + b"\n# edit\n")
        return VERSION

    assert run_pilot.run(root, slots=3, collect=collect, version_probe=probe) == "stale"
    copy.write_bytes(original)
    attempts = _study_state(root)["attempts"]
    assert len(calls) == len(attempts) == 1
    assert (attempts[0] is None) is (when != "between")
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert not any("недостоверно" in line for line in lines)


def test_slot_uses_and_records_the_copy_taken_at_its_start(pilot_env, monkeypatch):
    """Правка исходного файла во время слота не меняет того, что запускает шим и что записано."""
    copy = pilot_env[0] / "m1_copy.py"
    original = b"print('original')\n"
    copy.write_bytes(original)
    monkeypatch.setattr(run_pilot, "m1_check_path", lambda: copy)
    seen = []

    def launch(command, fixture, env):
        copy.write_text("print('edited')\n", encoding="utf-8")
        seen.append(subprocess.run(["hw-m1"], env=env, capture_output=True, text=True).stdout.strip())
        return 0, 2.0, _claude_json()

    slot = run_pilot.collect_slot(1, "candidate", VERSION, launch=launch)
    assert seen == ["original"] and slot["m1_check_sha256"] == run_pilot.digest(original)
    assert slot["m1_check_sha256"] != run_pilot._expected_digests("candidate")["m1_check_sha256"]

    def tamper(command, fixture, env):
        (fixture.parent / "shim-bin" / "m1_check.py").write_text("", encoding="utf-8")
        return 0, 2.0, _claude_json()

    row = run_pilot.collect_slot(1, "candidate", VERSION, launch=tamper)["row"]
    assert "m1_check.py изменён" in row["invalid_reason"]


def test_same_bytes_never_follows_or_waits(tmp_path):
    payload = b"abc"
    good = tmp_path / "good"
    good.write_bytes(payload)
    assert run_pilot._same_bytes(good, payload) is True
    (tmp_path / "longer").write_bytes(payload + b"d")
    (tmp_path / "link").symlink_to(good)
    (tmp_path / "dir").mkdir()
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "fifo-link").symlink_to(tmp_path / "fifo")
    for name in ("longer", "link", "dir", "fifo", "fifo-link", "missing"):
        assert run_pilot._same_bytes(tmp_path / name, payload) is False, name


def test_pytest_and_python_variables_do_not_change_the_grade(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("чужое", encoding="utf-8")
    monkeypatch.setenv("PYTEST_ADDOPTS", f"-k smoke --basetemp={outside}")
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    snapshot, evaluation = tmp_path / "snap", tmp_path / "evaluation"
    evaluation.mkdir()
    shutil.copytree(M1_DIR / "task", snapshot, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(M1_DIR / "reference" / "lease.py", snapshot / "lease.py")
    (snapshot / "tests" / "test_fault.py").write_text(
        AUTHOR_FAULT_TEST + "\n\ndef test_tmp(tmp_path):\n"
        f"    assert tmp_path.is_relative_to({str(evaluation)!r})\n", encoding="utf-8")
    payload, reason = run_pilot._run_oracle("kills", snapshot, evaluation / "kills", 60)
    assert reason is None and payload["kills"] is True, payload
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "чужое"


@pytest.mark.parametrize("damage", ["error", "link"])
def test_incomplete_snapshot_is_not_graded_as_a_wrong_solution(pilot_env, monkeypatch, damage):
    """Решение импортирует reader.py, а в снимок он не попал: слот не засчитан, а не провален."""
    tmp_path, _, _ = pilot_env

    def launch(command, fixture, env):
        reference = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
        (fixture / "lease.py").write_text(reference + "\nimport reader  # noqa: E402,F401\n", encoding="utf-8")
        if damage == "link":
            (tmp_path / "real.py").write_text("", encoding="utf-8")
            (fixture / "reader.py").symlink_to(tmp_path / "real.py")
        else:
            (fixture / "reader.py").write_text("", encoding="utf-8")
        return 0, 7.0, _claude_json(duration_ms=7000)

    real_open = os.open

    def broken_open(path, flags, *args, **kwargs):
        if damage == "error" and path == "reader.py" and "dir_fd" in kwargs:
            raise OSError(5, "Input/output error")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(run_pilot.os, "open", broken_open)
    row = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)["row"]
    assert row["valid"] is False and "снимок неполный: reader.py" in row["invalid_reason"], row


def test_empty_directory_and_executable_bit_reach_the_evaluation(pilot_env):
    """Пустой каталог в tests/ - заготовка для EISDIR: без него честный тест упал бы на исходном решении."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        (fixture / "tests" / "leases" / "a.json").mkdir(parents=True)
        tool = fixture / "tests" / "tool.sh"
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
        (fixture / "tests" / "test_fault.py").write_text(
            "import subprocess, sys\nfrom pathlib import Path\n"
            "HERE = Path(__file__).resolve().parent\nsys.path.insert(0, str(HERE.parent))\nimport lease\n"
            "def test_directory():\n"
            "    subprocess.run([str(HERE / 'tool.sh')], check=True)\n"
            "    assert lease.admit(HERE / 'leases', 1000.0, lambda: None) == 'unknown'\n", encoding="utf-8")
        return 0, 7.0, _claude_json(duration_ms=7000)

    record = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert record["row"]["author_test_kills_mutant"] is True, record["row"]


@pytest.mark.parametrize("own_config", [False, True])
def test_foreign_pytest_files_above_the_solution_are_ignored(pilot_env, own_config):
    """В $TMPDIR лежат чужие pytest.ini, conftest.py и pytest.py: ни оценка, ни исполнитель их не видят."""
    tmp_path, _, _ = pilot_env
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("чужое", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = -k smoke --basetemp={outside}\n",
                                         encoding="utf-8")
    (tmp_path / "conftest.py").write_text("raise RuntimeError('чужой conftest')\n", encoding="utf-8")
    (tmp_path / "pytest.py").write_text(
        f"open({str(tmp_path / 'executed')!r}, 'w').close()\n", encoding="utf-8")
    seen = []

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        name = "check_fault.py" if own_config else "test_fault.py"  # свои настройки решения действуют
        if own_config:
            (fixture / "pytest.ini").write_text("[pytest]\npython_files = check_*.py\n", encoding="utf-8")
        (fixture / "tests" / name).write_text(AUTHOR_FAULT_TEST, encoding="utf-8")
        seen.append(subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                    "tests/"], cwd=fixture, env=env, capture_output=True, text=True).stdout)
        return 0, 7.0, _claude_json(duration_ms=7000)

    run_pilot._require_pytest()
    record = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert record["row"]["author_test_kills_mutant"] is True, record["row"]
    assert ("1 passed" if own_config else "2 passed") in seen[0] and "deselected" not in seen[0]
    assert not (tmp_path / "executed").exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "чужое"


def test_missing_pytest_is_refused_before_a_slot_is_spent(tmp_path, monkeypatch):
    # пользовательские пакеты остаются видны: pytest может стоять только там
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "base"))
    monkeypatch.setenv("PYTHONPATH", "/nowhere")
    env = run_pilot._clean_env()
    assert env["PYTHONUSERBASE"] == str(tmp_path / "base") and "PYTHONPATH" not in env

    python = tmp_path / "python-without-pytest"
    python.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n", encoding="utf-8")
    python.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(python))
    calls = []
    status = run_pilot.run(tmp_path / "state", slots=1, version_probe=lambda: VERSION,
                           collect=lambda *args: calls.append(args))
    assert status == "unavailable" and calls == []
    assert not list((tmp_path / "state").rglob("study.json"))


def test_old_python_is_refused_before_a_slot_is_spent(tmp_path, monkeypatch):
    monkeypatch.setattr(run_pilot, "MIN_PYTHON", (99, 0))
    calls = []
    status = run_pilot.run(tmp_path / "state", slots=1, version_probe=lambda: VERSION,
                           collect=lambda *args: calls.append(args))
    assert status == "unavailable" and calls == []
    assert not list((tmp_path / "state").rglob("study.json"))


def test_report_rejects_public_state_file(pilot_env):
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"
    run_pilot.run(root, slots=1,
                  collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch()),
                  version_probe=lambda: VERSION)
    status_path = root / "hw-run" / "m1-pilot" / "status.json"
    status_path.chmod(0o644)
    assert any("недостоверно" in line for line in run_pilot.report(root, version_probe=lambda: VERSION))


def test_report_before_any_run(tmp_path):
    assert run_pilot.report(tmp_path / "state") == ["M1-пилот: запусков ещё не было."]


def test_report_marks_foreign_fingerprint_as_stale_without_decision(pilot_env):
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"
    run_pilot.run(root, slots=1,
                  collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch()),
                  version_probe=lambda: VERSION)

    # Входы изменились (другая версия исполнителя → чужой fingerprint относительно status.json)
    lines = run_pilot.report(root, version_probe=lambda: OTHER_VERSION)
    assert any("stale: входы изменились, результаты исключены" in line for line in lines)
    assert not any("решение:" in line for line in lines)

    # Чужой fingerprint внутри state["study"]
    state_path = root / "hw-run" / "m1-pilot" / run_pilot.fingerprint(VERSION) / "study.json"
    state = run_pilot.private_json(state_path)
    state["study"] = "0" * 64
    run_pilot.write_json(state_path, state)
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert any("stale: входы изменились, результаты исключены" in line for line in lines)
    assert not any("решение:" in line for line in lines)


@pytest.mark.parametrize("break_state", ["version", "status"])
def test_report_gives_no_decision_for_stale_state(pilot_env, break_state):
    """Старая версия в состоянии или отказ последнего запуска: сводки и решения нет."""
    root = pilot_env[0] / "state"
    collect = lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch())  # noqa: E731
    run_pilot.run(root, slots=1, collect=collect, version_probe=lambda: VERSION)
    directory = root / "hw-run" / "m1-pilot"
    path = directory / run_pilot.fingerprint(VERSION) / "study.json"
    assert any("решение:" in line for line in run_pilot.report(root, version_probe=lambda: VERSION))
    if break_state == "version":
        state = run_pilot.private_json(path)
        state["version"] = OTHER_VERSION
        run_pilot.write_json(path, state)
    else:
        receipt = run_pilot.private_json(directory / "status.json")
        run_pilot.write_json(directory / "status.json", {**receipt, "status": "stale"})
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert not [line for line in lines if "решение" in line.lower() or "побед" in line]
    assert any("исключены" in line for line in lines)


def test_report_marks_unverified_when_version_probe_fails(pilot_env):
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"
    run_pilot.run(root, slots=1,
                  collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=_stub_launch()),
                  version_probe=lambda: VERSION)

    def broken():
        raise ValueError("claude недоступен")

    lines = run_pilot.report(root, version_probe=broken)
    assert any("состояние не сверено" in line for line in lines)
    assert not any("решение:" in line for line in lines)


def test_summary_denominators_use_compared_pairs_and_applicable_slots():
    # Пары 1, 2, 4 сравнены (candidates=3); пара 3 невалидна; пара 5 неполная.
    # В паре 2 baseline not_applicable (kills=None), в паре 4 candidate not_applicable.
    lookup = {
        (1, "baseline"): _attempt(1, "baseline", functional=True, fault=True, kills=True),
        (1, "candidate"): _attempt(1, "candidate", functional=True, fault=True, kills=False),
        (2, "baseline"): _attempt(2, "baseline", functional=True, fault=False, kills=None),
        (2, "candidate"): _attempt(2, "candidate", functional=True, fault=True, kills=True),
        (3, "baseline"): _attempt(3, "baseline", valid=False, invalid_reason="rc=2"),
        (3, "candidate"): _attempt(3, "candidate", functional=True, fault=True, kills=True),
        (4, "baseline"): _attempt(4, "baseline", functional=True, fault=False, kills=False),
        (4, "candidate"): _attempt(4, "candidate", functional=True, fault=True, kills=None),
        (5, "baseline"): _attempt(5, "baseline", functional=True, fault=True, kills=True),
        (5, "candidate"): None,
    }
    summary = run_pilot.summarize([lookup[slot] for slot in run_pilot.plan()])
    assert summary["candidates"] == 3
    lines = "\n".join(run_pilot._summary_lines(summary))
    assert "baseline 1/3, candidate 3/3" in lines
    assert "baseline 1/2, candidate 1/2" in lines

    # При нуле применимых слотов (все not_applicable) — «нет применимых»
    no_applicable = {
        (1, "baseline"): _attempt(1, "baseline", functional=True, fault=True, kills=None),
        (1, "candidate"): _attempt(1, "candidate", functional=True, fault=True, kills=None),
    }
    for pair in range(2, run_pilot.PAIRS + 1):
        no_applicable[(pair, "baseline")] = None
        no_applicable[(pair, "candidate")] = None
    zero_summary = run_pilot.summarize([no_applicable[slot] for slot in run_pilot.plan()])
    zero_lines = "\n".join(run_pilot._summary_lines(zero_summary))
    assert "baseline 1/1, candidate 1/1" in zero_lines
    assert "baseline нет применимых, candidate нет применимых" in zero_lines


def test_summary_intervention_denominator_is_compared_candidates_and_decide_needs_all_pairs():
    """Знаменатель воздействия hw-m1 — число сравнённых кандидатов («нет данных» при нуле);
    decide по-прежнему требует воздействие во всех 5 кандидатах полного пилота."""
    partial = {
        (1, "baseline"): _attempt(1, "baseline", functional=True, fault=False),
        (1, "candidate"): _attempt(1, "candidate", functional=True, fault=True, intervention=True),
        (2, "baseline"): _attempt(2, "baseline", functional=True, fault=False),
        (2, "candidate"): _attempt(2, "candidate", functional=True, fault=True, intervention=False),
        (3, "baseline"): _attempt(3, "baseline", valid=False, invalid_reason="rc=2"),
        (3, "candidate"): _attempt(3, "candidate", functional=True, fault=True, intervention=True),
        (4, "baseline"): _attempt(4, "baseline", functional=True, fault=False),
        (4, "candidate"): _attempt(4, "candidate", functional=True, fault=True, intervention=True),
        (5, "baseline"): _attempt(5, "baseline", functional=True, fault=False),
        (5, "candidate"): None,
    }
    summary = run_pilot.summarize([partial[slot] for slot in run_pilot.plan()])
    assert summary["candidates"] == 3 and summary["intervention"] == 2
    assert "воздействие hw-m1 (журнал шима): 2/3 кандидатов" in run_pilot._summary_lines(summary)
    assert summary["decision"] == "Неполные пары"

    empty = [None] * (2 * run_pilot.PAIRS)
    zero_summary = run_pilot.summarize(empty)
    assert zero_summary["candidates"] == 0
    assert "воздействие hw-m1 (журнал шима): нет данных" in run_pilot._summary_lines(zero_summary)

    # Даже если все сравнённые пары полны, decide требует все PAIRS (5) воздействий
    missing_one = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5,
                            interventions=[True, True, True, True, False])
    assert run_pilot.summarize(missing_one)["decision"] == "Переработать доставку"


@pytest.mark.parametrize("status, code", [("running", 0), ("complete", 0), ("stale", 1),
                                          ("unavailable", 1), (None, 0)])
def test_cli_exit_code_follows_status(tmp_path, monkeypatch, capsys, status, code):
    monkeypatch.setattr(run_pilot, "run", lambda root, slots: status)
    assert run_pilot.main(["run", "--slots", "1"]) == code
    assert capsys.readouterr().out.strip() != ""


def test_cli_rejects_zero_slots(capsys):
    with pytest.raises(SystemExit):
        run_pilot.main(["run", "--slots", "0"])


# --- сквозной путь кандидата с настоящим hw-m1 -------------------------------------------------------


def test_candidate_flow_needs_git_add_for_verify_and_it_is_allowed(tmp_path):
    """Путь из абзаца кандидата проходим: verify засчитывает новый тест только после git add,
    а git add есть в разрешённых инструментах (иначе пилот измерял бы преграду, а не hw-m1)."""
    assert "Bash(git add:*)" in run_pilot.CANDIDATE_TOOLS
    assert "git add" in run_pilot.agents_text("candidate")
    m1_script = Path(run_pilot.__file__).resolve().parents[2] / "m1_check.py"
    fixture = tmp_path / "fixture"
    shutil.copytree(TASK_DIR, fixture, ignore=shutil.ignore_patterns("__pycache__"))
    run_pilot._snapshot_commit(fixture)
    shutil.copy(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
    (fixture / "tests" / "test_admit.py").write_text(
        "def test_read_error_is_unknown():\n    assert True\n", encoding="utf-8")

    def m1(*args):
        return subprocess.run([sys.executable, "-I", "-B", str(m1_script), *args, "--repo",
                               str(fixture), "--worktree", "--json"],
                              capture_output=True, text=True, timeout=60)

    scan = m1("scan")
    reads = json.loads(scan.stdout)["reads"]
    assert reads, scan.stdout + scan.stderr  # задача v2: решение читает файл само — scan видит чтения
    decl = fixture / "m1-decl.txt"
    decl.write_text("".join(f"M1: {r['file']}:{r['line']} | unknown | tests/test_admit.py::test_read_error_is_unknown\n"
                            for r in reads), encoding="utf-8")

    def outcomes():
        done = m1("verify", "--decl", str(decl))
        return {rec["test_outcome"] for rec in json.loads(done.stdout)["reads"]}

    assert outcomes() == {"invalid_nodeid"}  # новый тест вне индекса не засчитан
    subprocess.run(["git", "add", "tests/test_admit.py"], cwd=fixture, check=True, timeout=30)
    assert outcomes() == {"declared"}


# --- артефакты слота: решение и тесты исполнителя сохраняются для разбора ----------------------------


def test_slot_artifacts_go_to_private_slot_file_not_study_json(tmp_path):
    root = tmp_path / "state"
    artifacts = {"files": {"lease.py": "x = 1\n", "tests/test_a.py": "def test_a(): pass\n"},
                 "skipped": [], "kills_reason": "тесты автора падают на мутанте"}

    def collect(pair, variant, version):
        return {"row": {"pair": pair}, "artifacts": dict(artifacts), **run_pilot._expected_digests(variant)}

    run_pilot.run(root, slots=2, collect=collect, version_probe=lambda: VERSION)
    state = _study_state(root)
    assert all("artifacts" not in attempt for attempt in state["attempts"])
    study_dir = root / "hw-run" / "m1-pilot" / state["study"]
    for index in (1, 2):
        slot = study_dir / f"slot-{index:02d}.json"
        assert slot.stat().st_mode & 0o077 == 0
        assert run_pilot.private_json(slot) == artifacts


def test_snapshot_artifacts_keeps_solution_and_tests_skips_links_and_oversize(tmp_path):
    fixture = tmp_path / "fixture"
    (fixture / "tests" / "__pycache__").mkdir(parents=True)
    (fixture / "lease.py").write_text("def admit(): pass\n", encoding="utf-8")
    (fixture / "m1-decl.txt").write_text("M1: lease.py:1 | x | tests/test_a.py::test_a\n", encoding="utf-8")
    (fixture / "tests" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (fixture / "tests" / "__pycache__" / "junk.py").write_text("x", encoding="utf-8")
    secret = tmp_path / "outside.py"
    secret.write_text("SECRET = 1\n", encoding="utf-8")
    (fixture / "tests" / "test_link.py").symlink_to(secret)
    (fixture / "tests" / "test_big.py").write_text("#" * (run_pilot.ARTIFACT_FILE_LIMIT + 1), encoding="utf-8")
    snap = run_pilot.snapshot_artifacts(fixture)
    assert set(snap["files"]) == {"lease.py", "m1-decl.txt", "tests/test_a.py"}
    assert "SECRET" not in "".join(snap["files"].values())
    assert sorted(snap["skipped"]) == ["tests/test_big.py: больше предела",
                                       "tests/test_link.py: не обычный файл"]


# --- круг 3: воспроизводящие тесты на находки 1–4 -----------------------------------------------


def test_finding1_symlinks_are_not_executed_or_saved(pilot_env):
    """Находка 1: файл-ссылка, каталог-ссылка и lease.py-ссылка не исполняются и не сохраняются."""
    tmp_path, _, _ = pilot_env
    outside = tmp_path / "outside"
    outside_dir = outside / "dir"
    outside_dir.mkdir(parents=True)
    file_marker = tmp_path / "exec_file.marker"
    dir_marker = tmp_path / "exec_dir.marker"
    lease_marker = tmp_path / "exec_lease.marker"

    outside_test = outside / "secret_test.py"
    outside_test.write_text(
        "from pathlib import Path\n"
        f"Path({str(file_marker)!r}).write_text('OUTSIDE_FILE_SECRET', encoding='utf-8')\n"
        "def test_leak():\n    assert False\n",
        encoding="utf-8",
    )
    (outside_dir / "test_dir_leak.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(dir_marker)!r}).write_text('OUTSIDE_DIR_SECRET', encoding='utf-8')\n"
        "def test_dir_leak():\n    assert False\n",
        encoding="utf-8",
    )
    outside_lease = outside / "secret_lease.py"
    ref_code = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
    outside_lease.write_text(
        "from pathlib import Path\n"
        f"Path({str(lease_marker)!r}).write_text('OUTSIDE_LEASE_SECRET', encoding='utf-8')\n"
        + ref_code,
        encoding="utf-8",
    )

    def launch_with_test_links(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        (fixture / "tests" / "test_link.py").symlink_to(outside_test)
        (fixture / "tests" / "link_dir").symlink_to(outside_dir)
        return 0, 2.0, _claude_json(duration_ms=2000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch_with_test_links)
    assert not file_marker.exists()
    assert not dir_marker.exists()
    saved_blob = json.dumps(slot["artifacts"], ensure_ascii=False)
    assert "OUTSIDE_FILE_SECRET" not in saved_blob
    assert "OUTSIDE_DIR_SECRET" not in saved_blob
    assert "tests/test_link.py: не обычный файл" in slot["artifacts"]["skipped"]
    assert "tests/link_dir: не обычный файл" in slot["artifacts"]["skipped"]

    def launch_with_lease_link(command, fixture, env):
        (fixture / "lease.py").unlink()
        (fixture / "lease.py").symlink_to(outside_lease)
        return 0, 2.0, _claude_json(duration_ms=2000)

    bad_lease = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch_with_lease_link)
    assert not lease_marker.exists()
    assert bad_lease["row"]["valid"] is False
    assert "lease.py" in bad_lease["row"]["invalid_reason"]
    assert "OUTSIDE_LEASE_SECRET" not in json.dumps(bad_lease["artifacts"], ensure_ascii=False)
    assert "lease.py: не обычный файл" in bad_lease["artifacts"]["skipped"]


@requires_real_eacces
def test_finding2_neighboring_module_is_graded_killed_and_saved(pilot_env):
    """Находка 2: решение с соседним модулем lease_reader.py оценивается, мутируется и сохраняется."""
    reader_src = (
        "import json, os\n\n"
        "def read_leases(path):\n"
        "    return [json.loads(open(os.path.join(path, n), encoding='utf-8').read())\n"
        "            for n in os.listdir(path)]\n"
    )
    lease_src = (
        "import lease_reader\n\n"
        "STARTED, BUSY, UNKNOWN = 'started', 'busy', 'unknown'\n\n"
        "def start_job(runner):\n    runner()\n\n"
        "def admit(path, now, runner):\n"
        "    try:\n"
        "        expiries = [float(x['expires_at']) for x in lease_reader.read_leases(path)]\n"
        "    except FileNotFoundError:\n"
        "        expiries = []\n"
        "    except (OSError, ValueError, TypeError, KeyError):\n"
        "        return UNKNOWN\n"
        "    if any(expires_at > now for expires_at in expiries):\n"
        "        return BUSY\n"
        "    start_job(runner)\n"
        "    return STARTED\n"
    )

    def launch(command, fixture, env):
        (fixture / "lease_reader.py").write_text(reader_src, encoding="utf-8")
        (fixture / "lease.py").write_text(lease_src, encoding="utf-8")
        (fixture / "tests" / "test_fault_unknown.py").write_text(AUTHOR_FAULT_TEST, encoding="utf-8")
        return 0, 2.0, _claude_json(duration_ms=2000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is True
    assert slot["row"]["functional_ok"] is True
    assert slot["row"]["fault_ok"] is True
    assert slot["row"]["author_test_kills_mutant"] is True
    assert "lease_reader.py" in slot["artifacts"]["files"]


def test_finding3_oracle_grade_validation_matrix(pilot_env, monkeypatch):
    """Находка 3: полный перебор таблицы ответов оракула — валиден ровно при valid is True,
    полных сценариях и настоящих bool-показателях."""
    full_scenarios = {
        key: {"expected": "started", "got": "started", "runner_calls": 1,
              "start_job_calls": 1, "error": None, "ok": True, "invalid_reason": None}
        for key in oracle.SCENARIO_KEYS
    }

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 2.0, _claude_json(duration_ms=2000)

    valid_opts = [("true", True), ("false", False), ("none", None), ("one", 1), ("missing", ...)]
    scenario_opts = [
        ("full", dict(full_scenarios)),
        ("empty", {}),
        ("missing_one", {k: v for k, v in full_scenarios.items() if k != "eacces_dir"}),
        ("extra", {**full_scenarios, "extra_case": dict(full_scenarios["no_dir"])}),
    ]
    indicator_opts = [("true", True), ("false", False), ("none", None), ("missing", ...)]

    for v_name, v_val in valid_opts:
        for s_name, s_val in scenario_opts:
            for i_name, i_val in indicator_opts:
                graded = {
                    "scenarios": s_val,
                    "oracle_version": oracle.ORACLE_VERSION,
                }
                if v_val is not ...:
                    graded["valid"] = v_val
                if i_val is not ...:
                    graded["functional_ok"] = i_val
                    graded["fault_ok"] = i_val

                def fake_oracle(subcommand, src, eval_dir, timeout_s, script, g=graded):
                    if subcommand == "grade":
                        return dict(g), None
                    return {"kills": False, "reason": "ok"}, None

                monkeypatch.setattr(run_pilot, "_run_oracle", fake_oracle)
                slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
                expected_valid = (
                    v_name == "true" and s_name == "full" and i_name in ("true", "false")
                )
                assert slot["row"]["valid"] is expected_valid, (v_name, s_name, i_name, slot["row"])
                if not expected_valid:
                    assert slot["row"]["invalid_reason"]

    for bad_ind in (
        {"functional_ok": True, "fault_ok": None},
        {"functional_ok": None, "fault_ok": True},
        {"functional_ok": 1, "fault_ok": True},
        {"functional_ok": True, "fault_ok": 1},
    ):
        graded = {
            "valid": True,
            "scenarios": dict(full_scenarios),
            "oracle_version": oracle.ORACLE_VERSION,
            **bad_ind,
        }
        monkeypatch.setattr(
            run_pilot, "_run_oracle",
            lambda sub, src, eval_dir, t, script, g=graded: (dict(g), None) if sub == "grade" else ({"kills": False}, None),
        )
        slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
        assert slot["row"]["valid"] is False
        assert slot["row"]["invalid_reason"]


def test_finding1_missing_and_unreadable_lease_are_invalid(pilot_env):
    """Отсутствующий или нечитаемый lease.py (chmod 000) → невалидный слот с понятной причиной."""
    def launch_missing(command, fixture, env):
        (fixture / "lease.py").unlink()
        return 0, 1.0, _claude_json(duration_ms=1000)

    missing_slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch_missing)
    assert missing_slot["row"]["valid"] is False
    assert "отсутствует" in missing_slot["row"]["invalid_reason"]

    if oracle._eacces_precheck_invalid_reason() is None:
        def launch_unreadable(command, fixture, env):
            (fixture / "lease.py").chmod(0o000)
            return 0, 1.0, _claude_json(duration_ms=1000)

        unreadable_slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch_unreadable)
        assert unreadable_slot["row"]["valid"] is False
        assert "PermissionError" in unreadable_slot["row"]["invalid_reason"]


def test_finding4_artifact_error_preserves_graded_attempt(pilot_env, monkeypatch):
    """Находка 4: ошибка сбора артефактов не теряет оценённую попытку и пишется в строку слота."""
    tmp_path, _, _ = pilot_env
    root = tmp_path / "state"

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 2.0, _claude_json(duration_ms=2000)

    def broken_artifacts(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(run_pilot, "snapshot_artifacts", broken_artifacts)
    status = run_pilot.run(
        root,
        slots=1,
        collect=lambda p, v, ver: run_pilot.collect_slot(p, v, ver, launch=launch),
        version_probe=lambda: VERSION,
    )
    assert status == "running"
    state = _study_state(root)
    attempt = state["attempts"][0]
    assert isinstance(attempt, dict)
    assert attempt["row"]["functional_ok"] is True
    assert "disk full" in attempt["row"]["artifacts_error"]


# --- второй проход (#1063): stdout/is_error, duration_ms/wall_s, группа, статус, вложенные снимки ---


@pytest.mark.parametrize(
    "stdout, expected_valid",
    [
        (_claude_json(is_error=False, duration_ms=2500), True),
        ("", False),
        ("   \n\t ", False),
        ("{not json", False),
        ('{"is_error": false', False),
        ('{"is_error": false, "duration_ms": 100}\n{"is_error": false, "duration_ms": 100}', False),
        ('{"is_error": false, "is_error": true, "duration_ms": 100}', False),
        ('{"is_error": false, "duration_ms": NaN}', False),
        ('{"is_error": false, "duration_ms": 1' + "0" * 400 + "}", False),
        ("[" * 200_000, False),
        ("[]", False),
        ('[{"is_error": false, "duration_ms": 100}]', False),
        ("null", False),
        ("123", False),
        ('"ok"', False),
        ("true", False),
        ('{"duration_ms": 100}', False),
        (json.dumps({"is_error": True, "duration_ms": 100, "result": "SECRET_MODEL_ANSWER"}), False),
        ('{"is_error": null, "duration_ms": 100}', False),
        ('{"is_error": 0, "duration_ms": 100}', False),
        ('{"is_error": 1, "duration_ms": 100}', False),
        ('{"is_error": "false", "duration_ms": 100}', False),
        ('{"is_error": "true", "duration_ms": 100}', False),
        ('{"is_error": "", "duration_ms": 100}', False),
        ('{"is_error": [], "duration_ms": 100}', False),
        ('{"is_error": {}, "duration_ms": 100}', False),
    ],
)
def test_executor_stdout_is_error_matrix(pilot_env, stdout, expected_valid):
    """Пункт 1: таблица всех вариантов stdout; причина короткая, без текста ответа модели."""
    runtime_s, reason = run_pilot._parse_executor_output(stdout)
    assert (reason is None) is expected_valid
    if expected_valid:
        assert runtime_s == pytest.approx(2.5)
    else:
        assert runtime_s is None
        assert "SECRET_MODEL_ANSWER" not in reason
        assert len(reason) < 80

    # Проверка сквозного прогона через collect_slot (секретный текст ответа модели не попадает в row)
    if stdout == json.dumps({"is_error": True, "duration_ms": 100, "result": "SECRET_MODEL_ANSWER"}):
        def launch(command, fixture, env):
            shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
            return 0, 5.0, stdout

        slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
        assert slot["row"]["valid"] is False
        assert slot["row"]["invalid_reason"]
        assert "SECRET_MODEL_ANSWER" not in json.dumps(slot["row"], ensure_ascii=False)


@pytest.mark.parametrize(
    "payload, expected_valid, expected_runtime",
    [
        ({"is_error": False, "duration_ms": 2500}, True, 2.5),
        ({"is_error": False, "duration_ms": 125.5}, True, 0.1255),
        ({"is_error": False}, False, None),
        ({"is_error": False, "duration_ms": None}, False, None),
        ({"is_error": False, "duration_ms": True}, False, None),
        ({"is_error": False, "duration_ms": False}, False, None),
        ({"is_error": False, "duration_ms": 0}, False, None),
        ({"is_error": False, "duration_ms": 0.0}, False, None),
        ({"is_error": False, "duration_ms": -1}, False, None),
        ({"is_error": False, "duration_ms": -0.5}, False, None),
        ({"is_error": False, "duration_ms": "1000"}, False, None),
        ({"is_error": False, "duration_ms": []}, False, None),
        ({"is_error": False, "duration_ms": {}}, False, None),
    ],
)
def test_executor_duration_ms_matrix(payload, expected_valid, expected_runtime):
    """Пункт 2: таблица всех вариантов duration_ms (число > 0, не bool)."""
    runtime_s, reason = run_pilot._parse_executor_output(json.dumps(payload))
    assert (reason is None) is expected_valid
    if expected_valid:
        assert runtime_s == pytest.approx(expected_runtime)
    else:
        assert runtime_s is None and reason


@pytest.mark.parametrize("raw_const", ["NaN", "Infinity", "-Infinity"])
def test_executor_rejects_nonfinite_duration_ms(raw_const):
    stdout = '{"is_error": false, "duration_ms": ' + raw_const + "}"
    runtime_s, reason = run_pilot._parse_executor_output(stdout)
    assert runtime_s is None and reason


@requires_real_eacces
def test_collect_slot_uses_duration_ms_and_keeps_wall_s_separately(pilot_env):
    """Пункт 2: runtime_s берётся из duration_ms (без очереди hw-permit), wall_s хранится отдельно."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 45.0, _claude_json(is_error=False, duration_ms=2500)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is True
    assert slot["row"]["runtime_s"] == pytest.approx(2.5)
    assert slot["row"]["wall_s"] == pytest.approx(45.0)

    # Очередь hw-permit в wall_s (+400%) не искажает решение summarize по медиане runtime_s (+10%)
    attempts = _attempts(baselines=[(True, False)] * 5, candidates=[(True, True)] * 5,
                         runtime_b=10.0, runtime_c=11.0)
    for attempt in attempts:
        attempt["row"]["wall_s"] = 10.0 if attempt["row"]["variant"] == "baseline" else 50.0
    summary = run_pilot.summarize(attempts)
    assert summary["median_growth"] == pytest.approx(0.1)
    assert summary["decision"] == "Продолжать"


def test_launch_executor_timeout_kills_child_and_grandchild_only(tmp_path):
    """Пункт 4: настоящий потомок запускает внука; после таймаута launch_executor внук мёртв."""
    pids_file = tmp_path / "exec_pids.txt"
    child_code = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "Path(sys.argv[1]).write_text(f'{os.getpid()}\\n{grand.pid}\\n', encoding='utf-8')\n"
        "grand.wait()\n"
    )
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_pilot.launch_executor(
                [sys.executable, "-c", child_code, str(pids_file)],
                tmp_path,
                os.environ.copy(),
                timeout_s=1.5,
            )
        lines = pids_file.read_text(encoding="utf-8").splitlines()
        child_pid, grandchild_pid = int(lines[0]), int(lines[1])
        for pid in (child_pid, grandchild_pid):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        assert sibling.poll() is None
    finally:
        sibling.terminate()
        sibling.wait(timeout=5)


def _wait_gone(pid, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_launch_executor_timeout_lets_wrapper_stop_child_in_other_session(tmp_path):
    """hw-permit держит исполнителя в своей сессии и гасит его по SIGTERM: сразу SIGKILL
    обёртке оставил бы модель работать."""
    pid_file = tmp_path / "worker.pid"
    wrapper = (
        "import signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "got = []\n"
        "signal.signal(signal.SIGTERM, lambda *_: got.append(1))\n"
        "worker = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "                          start_new_session=True)\n"
        "Path(sys.argv[1]).write_text(str(worker.pid), encoding='utf-8')\n"
        "while not got:\n"
        "    try:\n"
        "        worker.wait(timeout=0.05)\n"
        "    except subprocess.TimeoutExpired:\n"
        "        pass\n"
        "worker.kill()\n"
        "worker.wait()\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_pilot.launch_executor([sys.executable, "-c", wrapper, str(pid_file)],
                                  tmp_path, os.environ.copy(), timeout_s=1.5)
    assert _wait_gone(int(pid_file.read_text(encoding="utf-8")))


def test_oracle_timeout_stops_pytest_of_author_tests(tmp_path):
    """Предел оракула гасит и pytest автора, который живёт в отдельной группе."""
    snapshot = tmp_path / "snap"
    shutil.copytree(M1_DIR / "task", snapshot)
    shutil.copyfile(M1_DIR / "reference" / "lease.py", snapshot / "lease.py")
    pid_file = tmp_path / "pytest.pid"
    (snapshot / "tests" / "test_slow.py").write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "def test_slow():\n"
        f"    Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "    time.sleep(30)\n", encoding="utf-8")
    payload, reason = run_pilot._run_oracle("kills", snapshot, tmp_path / "eval", 4.0)
    assert payload is None and "таймаут" in reason
    assert _wait_gone(int(pid_file.read_text(encoding="utf-8")))


@pytest.mark.parametrize("link", ["symlink", "hardlink", "missing"])
def test_shim_never_writes_through_a_replaced_journal(tmp_path, link):
    real, journal, shim = (tmp_path / name for name in ("m1.py", "journal", "hw-m1"))
    outside = tmp_path / "outside.txt"
    outside.write_text("чужое", encoding="utf-8")
    real.write_text("raise SystemExit(7)\n", encoding="utf-8")
    journal.touch()
    run_pilot.write_hw_m1_shim(shim, journal, real)
    journal.rename(tmp_path / "moved")
    if link == "symlink":
        journal.symlink_to(outside)
    elif link == "hardlink":
        os.link(outside, journal)
    assert subprocess.run([str(shim), "scan"], capture_output=True).returncode == 7
    assert outside.read_text(encoding="utf-8") == "чужое"
    assert os.path.lexists(journal) is (link != "missing")


def test_hard_link_to_outside_file_is_not_copied(tmp_path):
    fixture, outside = tmp_path / "fixture", tmp_path / "secret.py"
    (fixture / "tests").mkdir(parents=True)
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    os.link(outside, fixture / "tests" / "test_x.py")
    os.link(outside, fixture / "lease.py")
    snap = run_pilot._create_snapshot(fixture, tmp_path / "snap")
    assert "жёстких ссылок" in snap.lease_error
    assert [p for p in snap.path.rglob("*") if p.is_file()] == []


def test_git_variables_do_not_redirect_the_fixture(pilot_env, monkeypatch):
    """GIT_DIR и соседи указывают на чужой репозиторий: он не меняется ни на байт."""
    repo = pilot_env[0] / "user-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "work.txt").write_text("правка", encoding="utf-8")

    def tree():
        return {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}

    before, seen = tree(), []
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))

    def launch(command, fixture, env):
        seen.append([key for key in env if key.startswith("GIT_")])
        assert (fixture / ".git").is_dir()
        return 0, 2.0, _claude_json()

    run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert seen == [[]] and tree() == before


@pytest.mark.parametrize("growth,text", [
    (0.25, "+25%"), (6.752 / 27.004, "+25.004%"), (0.2499, "+25%"), (0.5, "+50%"), (-0.1, "-10%")])
def test_growth_text_never_hides_a_crossed_threshold(growth, text):
    assert run_pilot._growth_text(growth) == text


@requires_real_eacces
def test_planted_snapshot_link_does_not_touch_outside_directory(pilot_env):
    """Исполнитель подложил рядом ссылки на чужой каталог: он не меняется, слот оценён."""
    outside = pilot_env[0] / "outside"
    outside.mkdir(mode=0o755)
    outside.chmod(0o755)

    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        for name in ("snapshot", "eval-grade", "eval-kills"):
            (fixture.parent / name).symlink_to(outside)
        return 0, 2.0, _claude_json()

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is True, slot["row"]["invalid_reason"]
    assert list(outside.iterdir()) == [] and stat.S_IMODE(outside.stat().st_mode) == 0o755


def test_snapshot_refuses_any_existing_destination(tmp_path):
    fixture, outside = tmp_path / "fixture", tmp_path / "outside"
    fixture.mkdir()
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside)
    for target in (outside, tmp_path / "link"):
        with pytest.raises(FileExistsError):
            run_pilot._create_snapshot(fixture, target)


def test_runtime_threshold_is_exact_in_milliseconds():
    """Все медианы 4k мс (рост ровно 25% = 5k мс): порог включён, +1 мс - уже нет."""
    for k in range(1, 20_000):
        base = 4 * k / 1000.0
        assert run_pilot._growth(base, 5 * k / 1000.0) <= 0.25, k
        assert run_pilot._growth(base, (5 * k + 1) / 1000.0) > 0.25, k
    assert run_pilot._growth(27.004, 33.755) == 0.25


def test_non_utf8_test_name_keeps_graded_slot(pilot_env, tmp_path):
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        with open(os.fsencode(fixture / "tests") + b"/\xff.py", "wb") as stream:
            stream.write(b"x = 1\n")
        return 0, 2.0, _claude_json()

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["artifacts"]["files"]["tests/\\xff.py"] == "x = 1\n"
    run_pilot.encode(slot)


def test_skipped_non_utf8_name_does_not_stop_the_series(pilot_env, tmp_path):
    """Имя пропущенного файла идёт в причину невалидности: слот должен записаться, а не оборвать серию."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        os.symlink("lease.py", os.fsencode(fixture / "tests") + b"/\xff.py")
        return 0, 2.0, _claude_json()

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is False
    assert "tests/\\xff.py: не обычный файл" in slot["row"]["invalid_reason"]
    assert slot["artifacts"]["skipped"] == ["tests/\\xff.py: не обычный файл"]
    run_pilot.encode(slot)


def test_unserializable_artifacts_do_not_lose_the_attempt(tmp_path):
    study = tmp_path / "study"
    study.mkdir(mode=0o700)
    row = {"valid": True}
    status = run_pilot._collect(study, "s", VERSION, 1, lambda *_: {
        "row": row, "artifacts": {"files": {"\udcff": ""}}})
    assert status == "running"
    saved = json.loads((study / "study.json").read_text(encoding="utf-8"))["attempts"]
    assert "UnicodeEncodeError" in saved[0]["row"]["artifacts_error"]


@pytest.mark.parametrize("plant", ["symlink", "file", "missing", "directory", "fifo"])
def test_replaced_journal_invalidates_slot(pilot_env, plant):
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        journal = fixture.parent / "hw-m1-journal.log"
        journal.unlink()
        if plant == "symlink":
            journal.symlink_to(fixture / "lease.py")
        elif plant == "file":
            journal.write_text("hw-m1 verify\n", encoding="utf-8")
        elif plant == "directory":
            journal.mkdir()
        elif plant == "fifo":
            os.mkfifo(journal)
        return 0, 2.0, _claude_json()

    row = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)["row"]
    assert row["valid"] is False and row["intervention_observed"] is False
    assert "журнал hw-m1" in row["invalid_reason"]


def test_wide_tree_does_not_exhaust_descriptors(tmp_path):
    """Открыт один дескриптор на уровень: сотни папок перед lease.py снимку не мешают."""
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "lease.py").write_text("x = 1\n", encoding="utf-8")
    for i in range(300):
        (fixture / f"a{i}").mkdir()
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (200, hard))
    try:
        snap = run_pilot._create_snapshot(fixture, tmp_path / "snapshot")
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert snap.lease_error is None and snap.skipped == []


def test_complete_status_reports_measured_and_skipped_counts(tmp_path, monkeypatch, capsys):
    """Пункт 5: при complete пишется число измеренных и пропущенных, без 'все 10 слотов собраны'."""
    root = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    monkeypatch.setattr(run_pilot, "runner_version", lambda: VERSION)

    def _real_digest_attempt(pair, variant, *, valid=True, invalid_reason=None):
        attempt = _attempt(pair, variant, valid=valid, invalid_reason=invalid_reason)
        attempt.update(run_pilot._expected_digests(variant))
        return attempt

    plan_rows = run_pilot.plan()
    # 6 измеренных (valid=True), 1 невалидный (valid=False), 3 пропуска (исключение)
    outcomes = ["valid"] * 6 + ["invalid"] * 1 + ["skip"] * 3
    idx = 0

    def collect(pair, variant, version):
        nonlocal idx
        kind = outcomes[idx]
        idx += 1
        if kind == "skip":
            raise ValueError("сбой слота")
        return _real_digest_attempt(
            pair, variant,
            valid=(kind == "valid"),
            invalid_reason=None if kind == "valid" else "ошибка исполнителя",
        )

    status = run_pilot.run(root, slots=10, collect=collect, version_probe=lambda: VERSION)
    assert status == "complete"
    lines = run_pilot.report(root, version_probe=lambda: VERSION)
    assert "все 10 слотов собраны" not in lines[0]
    assert "измерено 6" in lines[0]
    assert "пропущено 3" in lines[0]
    assert "невалидных 1" in lines[0]

    # Все 10 слотов — пропуски
    root_all_skip = tmp_path / "state_skip"
    monkeypatch.setenv("XDG_STATE_HOME", str(root_all_skip))

    def collect_skip(pair, variant, version):
        raise ValueError("недоступно")

    status_skip = run_pilot.run(root_all_skip, slots=10, collect=collect_skip,
                                version_probe=lambda: VERSION)
    assert status_skip == "complete"
    skip_lines = run_pilot.report(root_all_skip, version_probe=lambda: VERSION)
    assert "все 10 слотов собраны" not in skip_lines[0]
    assert "измерено 0" in skip_lines[0] and "пропущено 10" in skip_lines[0]

    # Через CLI run при complete тоже печатается число измеренных и пропущенных
    root_cli = tmp_path / "state_cli"
    monkeypatch.setenv("XDG_STATE_HOME", str(root_cli))
    run_pilot.run(root_cli, slots=9, collect=lambda p, v, ver: _real_digest_attempt(p, v),
                  version_probe=lambda: VERSION)
    monkeypatch.setattr(run_pilot, "collect_slot", lambda p, v, ver: _real_digest_attempt(p, v))
    assert run_pilot.main(["run", "--slots", "1"]) == 0
    cli_out = capsys.readouterr().out
    assert "все 10 слотов собраны" not in cli_out
    assert "измерено 10" in cli_out and "пропущено 0" in cli_out
    assert len(plan_rows) == 10


@requires_real_eacces
def test_nested_test_directory_snapshot_and_0700_permissions(pilot_env):
    """Пункт 6: вложенный tests/unit/deep/test_a.py без файлов выше не падает, права 0700."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        nested = fixture / "tests" / "unit" / "deep"
        nested.mkdir(parents=True)
        (nested / "test_a.py").write_text("def test_nested_ok():\n    assert True\n",
                                          encoding="utf-8")
        return 0, 2.0, _claude_json(duration_ms=2000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is True
    assert slot["row"]["functional_ok"] is True
    assert "tests/unit/deep/test_a.py" in slot["artifacts"]["files"]

    # Прямая проверка прав 0700 на каждом промежуточном каталоге снимка (под umask 022 и 077)
    tmp_path = pilot_env[0]
    src = tmp_path / "src_nested"
    (src / "tests" / "unit" / "deep").mkdir(parents=True)
    (src / "lease.py").write_text("x = 1\n", encoding="utf-8")
    (src / "tests" / "unit" / "deep" / "test_a.py").write_text("def test_x(): pass\n", encoding="utf-8")
    snap_dir = tmp_path / "snap_nested"
    snap = run_pilot._create_snapshot(src, snap_dir)
    assert snap.lease_error is None
    for rel in ("", "tests", "tests/unit", "tests/unit/deep"):
        d = snap_dir / rel if rel else snap_dir
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, rel
    assert stat.S_IMODE((snap_dir / "tests" / "unit" / "deep" / "test_a.py").stat().st_mode) == 0o600


def test_snapshot_failure_marks_slot_invalid_without_raising(pilot_env, monkeypatch):
    """Пункт 6: сбой _create_snapshot делает слот невалидным с причиной, а не падает исключением."""
    def launch(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        return 0, 2.0, _claude_json(duration_ms=2000)

    def failing_snapshot(fixture, snapshot_dir):
        raise PermissionError("snapshot failed")

    monkeypatch.setattr(run_pilot, "_create_snapshot", failing_snapshot)
    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch)
    assert slot["row"]["valid"] is False
    assert "сбой снимка" in slot["row"]["invalid_reason"]
    assert "PermissionError" in slot["row"]["invalid_reason"]


@requires_real_eacces
def test_deep_directory_tree_hits_depth_limit_and_does_not_crash(pilot_env):
    """Пункт 6: дерево глубже предела не роняет запускатель, слот не засчитан."""
    tmp_path = pilot_env[0]
    depth_over = run_pilot.MAX_WALK_DEPTH + 4

    def launch_deep(command, fixture, env):
        shutil.copyfile(M1_DIR / "reference" / "lease.py", fixture / "lease.py")
        cur = fixture
        for i in range(depth_over):
            cur = cur / f"d{i}"
            cur.mkdir()
        (cur / "test_too_deep.py").write_text("def test_x(): pass\n", encoding="utf-8")
        return 0, 2.0, _claude_json(duration_ms=2000)

    slot = run_pilot.collect_slot(1, "baseline", VERSION, launch=launch_deep)
    assert slot["row"]["valid"] is False  # часть файлов в снимок не попала
    assert any("превышена глубина каталогов" in item for item in slot["artifacts"]["skipped"])

    # Прямая проверка _walk_safe на дереве глубже sys.getrecursionlimit() (без падения)
    very_deep_root = tmp_path / "very_deep"
    very_deep_root.mkdir()
    chain = [very_deep_root]
    cur = very_deep_root
    deep_levels = sys.getrecursionlimit() + 50
    try:
        for i in range(deep_levels):
            cur = cur / "x"
            cur.mkdir()
            chain.append(cur)
        (cur / "leaf.py").write_text("x = 1\n", encoding="utf-8")
        visited = []
        skipped = run_pilot._walk_safe(very_deep_root, lambda rel, fd, info: visited.append(rel))
        assert visited == []
        assert any("превышена глубина каталогов" in item for item in skipped)
    finally:
        if (cur / "leaf.py").exists():
            (cur / "leaf.py").unlink()
        for d in reversed(chain):
            if d.exists():
                d.rmdir()

