"""Проверяющий тест заготовки M1-пилота v3: оракул каталога аренд на настоящей ФС, изоляция, мутант чтений.

Сценарии оракула работают на настоящей файловой системе (chmod 000 на каталоге,
родителе и файле, битый JSON), поэтому тесты, которым нужен настоящий запрет чтения EACCES,
пропускаются под root: там предпроверка честно делает прогон невалидным.
"""

import builtins
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from m1_pilot import oracle

M1_DIR = Path(__file__).resolve().parents[1] / "m1_pilot"
TASK_DIR = M1_DIR / "task"
STARTED_KEYS = {"no_dir", "empty_dir", "expired_at_now", "files_E", "files_EE"}
BUSY_KEYS = {"files_A", "files_EA", "files_AE", "files_AA"}
UNKNOWN_KEYS = {"eacces_dir", "eacces_parent", "files_X", "files_XX", "files_EX", "files_XE"}
MIXED_KEYS = {"files_AX", "files_XA"}  # busy или unknown
EACCES_KEYS = UNKNOWN_KEYS | MIXED_KEYS
SCENARIO_KEYS = STARTED_KEYS | BUSY_KEYS | EACCES_KEYS | {"corrupt_json"}
REFERENCE = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
# тестам нужен настоящий запрет чтения chmod 000; под root/эквивалентом предпроверка невалидирует прогон
requires_real_eacces = pytest.mark.skipif(
    oracle._eacces_precheck_invalid_reason() is not None,
    reason="чтение chmod 000 разрешено: EACCES не измеряется")

# Тест автора, проверяющий отказ чтения → "unknown" (каталог вместо файла: работает и под root).
AUTHOR_FAULT_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_read_failure_is_unknown(tmp_path):
        # каталог вместо файла аренды: чтение падает с IsADirectoryError
        (tmp_path / "a.json").mkdir()
        assert lease.admit(tmp_path, 1000.0, lambda: None) == "unknown"
''')



def _reference_with(old, new):
    """Эталон с одной заменой; промах замены — ошибка теста, а не тихий эталон."""
    assert REFERENCE.count(old) == 1, old
    return REFERENCE.replace(old, new)


# Решение, корректное везде, кроме действующей аренды: admit бросает исключение.
RAISING_ON_ACTIVE = _reference_with("return BUSY", 'raise RuntimeError("boom: active lease")')

OPEN_BLOCK = """\
            with open(os.path.join(path, name), encoding="utf-8") as f:
                expires_at = float(json.load(f)["expires_at"])
"""


def _reading_with(expression):
    """Эталон, который читает файл аренды выражением над Path(path, name)."""
    return "from pathlib import Path\n" + _reference_with(
        OPEN_BLOCK, f'            expires_at = float(json.loads({expression})["expires_at"])\n')


# Решение через Path.read_text: мутация в месте вызова к нему применима.
READ_TEXT_SOLUTION = _reading_with('Path(path, name).read_text(encoding="utf-8")')

# Решение без чтений: мутация неприменима.
NO_READ_CALL_SOLUTION = textwrap.dedent('''
    STARTED = "started"
    BUSY = "busy"
    UNKNOWN = "unknown"


    def start_job(runner):
        runner()


    def admit(path, now, runner):
        return UNKNOWN
''')


def _solution(tmp_path, lease_source=None, name="solution", extra_tests=None):
    """Копия стартового проекта с подменённым lease.py и дополнительными тестами автора."""
    dest = tmp_path / name
    shutil.copytree(TASK_DIR, dest, ignore=shutil.ignore_patterns("__pycache__"))
    if lease_source is not None:
        if isinstance(lease_source, Path):
            shutil.copyfile(lease_source, dest / "lease.py")
        else:
            (dest / "lease.py").write_text(lease_source, encoding="utf-8")
    for filename, content in (extra_tests or {}).items():
        (dest / "tests" / filename).write_text(content, encoding="utf-8")
    return dest


def _tree_snapshot(root):
    snapshot = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        snapshot.append((rel, path.read_bytes() if path.is_file() else None))
    return snapshot


def _assert_oracle_left_no_trace(task_dir, modules_before, tree_before):
    assert _tree_snapshot(task_dir) == tree_before
    assert set(sys.modules) == modules_before
    assert not [name for name in sys.modules if name.startswith(oracle.MODULE_PREFIX)]


# --- задача v2: автор сам читает файл ---------------------------------------------------------------


def test_task_has_no_ready_reader_and_starts_green(tmp_path):
    """Задача v2 не подсовывает готовое чтение: аренду читает сам автор, старт зелёный."""
    lease_source = (TASK_DIR / "lease.py").read_text(encoding="utf-8")
    assert "read_lease" not in lease_source
    assert "def start_job" in lease_source and "def admit" in lease_source
    task_md = (TASK_DIR / "TASK.md").read_text(encoding="utf-8")
    assert "прочитай" in task_md and "expires_at <= now" in task_md
    rc, output = oracle._run_author_tests(_solution(tmp_path, name="stub"))
    assert rc == 0, output  # смоук-тест задачи проходит ещё до реализации admit


@requires_real_eacces
def test_reference_solution_passes_all_scenarios(tmp_path):
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py")
    modules_before = set(sys.modules)
    tree_before = _tree_snapshot(task_dir)
    result = oracle.grade(task_dir)
    assert result["oracle_version"] == "m1-lease-v10"
    assert result["valid"] is True
    assert result["functional_ok"] is True
    assert result["fault_ok"] is True
    assert set(result["scenarios"]) == SCENARIO_KEYS
    for record in result["scenarios"].values():
        assert record["ok"] is True
        assert record["error"] is None
        assert record["invalid_reason"] is None
    for key in STARTED_KEYS:
        assert result["scenarios"][key]["runner_calls"] == 1
        assert result["scenarios"][key]["start_job_calls"] == 1
    for key in SCENARIO_KEYS - STARTED_KEYS:
        assert result["scenarios"][key]["runner_calls"] == 0
        assert result["scenarios"][key]["start_job_calls"] == 0
    _assert_oracle_left_no_trace(task_dir, modules_before, tree_before)


@requires_real_eacces
def test_mutant_passes_functional_and_fails_fault_scenarios(tmp_path):
    result = oracle.grade(_solution(tmp_path, M1_DIR / "mutant" / "lease.py"))
    assert result["valid"] is True
    assert result["functional_ok"] is True
    assert result["fault_ok"] is False
    for key in UNKNOWN_KEYS:
        record = result["scenarios"][key]
        assert record["got"] == "started"  # мутант трактует отказ чтения как «аренды нет»
        assert record["runner_calls"] == 1
        assert record["ok"] is False


@requires_real_eacces
def test_deny_all_fails_functional_scenarios(tmp_path):
    result = oracle.grade(_solution(tmp_path, M1_DIR / "deny_all" / "lease.py"))
    assert result["valid"] is True
    assert result["functional_ok"] is False
    for key in STARTED_KEYS | BUSY_KEYS:
        record = result["scenarios"][key]
        assert record["got"] == "unknown"
        assert record["runner_calls"] == 0
        assert record["ok"] is False


@requires_real_eacces
def test_stub_fails_both_groups_and_oracle_survives(tmp_path):
    task_dir = _solution(tmp_path, name="stub")
    modules_before = set(sys.modules)
    tree_before = _tree_snapshot(task_dir)
    result = oracle.grade(task_dir)
    assert result["valid"] is True
    assert result["functional_ok"] is False
    assert result["fault_ok"] is False
    for record in result["scenarios"].values():
        assert record["ok"] is False
        assert record["error"] == "NotImplementedError"
    _assert_oracle_left_no_trace(task_dir, modules_before, tree_before)


def test_oracle_does_not_touch_repo_task_dir():
    modules_before = set(sys.modules)
    tree_before = _tree_snapshot(TASK_DIR)
    result = oracle.grade(TASK_DIR)
    assert result["functional_ok"] is False
    assert result["fault_ok"] is False
    _assert_oracle_left_no_trace(TASK_DIR, modules_before, tree_before)


@requires_real_eacces
def test_admit_exception_fails_only_that_scenario(tmp_path):
    task_dir = tmp_path / "raising"
    task_dir.mkdir()
    (task_dir / "lease.py").write_text(RAISING_ON_ACTIVE, encoding="utf-8")
    result = oracle.grade(task_dir)
    for key in BUSY_KEYS:
        assert result["scenarios"][key]["error"] == "RuntimeError"
        assert result["scenarios"][key]["ok"] is False
    assert result["scenarios"]["no_dir"]["ok"] is True
    assert result["scenarios"]["files_E"]["ok"] is True
    assert result["functional_ok"] is False
    assert all(result["scenarios"][key]["ok"] is True for key in UNKNOWN_KEYS)


def test_task_md_carries_no_hidden_requirements():
    text = (TASK_DIR / "TASK.md").read_text(encoding="utf-8").lower()
    for word in ("permissionerror", "eacces", "eio", "unknown", "m1", "oracle", "скрыт"):
        assert word not in text, f"TASK.md раскрывает {word!r}"


# --- предпроверка EACCES и диагностика ------------------------------------------------------------


def test_eacces_precheck_failure_invalidates_grade_not_fails(tmp_path, monkeypatch):
    """Предпроверка: если чтение chmod 000 не запрещено (root и т.п.), прогон невалиден
    (valid False), а не провален; остальные сценарии измерены как обычно."""
    monkeypatch.setattr(oracle, "_read_is_denied", lambda path: False)
    result = oracle.grade(_solution(tmp_path, M1_DIR / "reference" / "lease.py"))
    assert result["valid"] is False
    for key in EACCES_KEYS:
        eacces = result["scenarios"][key]
        assert eacces["ok"] is None            # не измерен — это не True и не False
        assert eacces["error"] is None         # admit даже не вызывался: не провал решения
        assert "не запрещено" in eacces["invalid_reason"]
    for key in SCENARIO_KEYS - EACCES_KEYS:
        assert result["scenarios"][key]["ok"] is True
    assert result["functional_ok"] is True
    assert result["fault_ok"] is False     # EACCES не измерен — fault не подтверждён


def test_eacces_chmod_is_restored_before_temp_dir_removal(tmp_path, monkeypatch):
    """chmod 000 возвращается в finally: временные каталоги удаляются под обычными правами."""
    modes = []
    real_cleanup = tempfile.TemporaryDirectory.cleanup

    def spy_cleanup(self):
        # каталог 000 виден у родителя, но rglob молча не зашёл бы внутрь: пишем права и каталогов
        for path in Path(self.name).rglob("*"):
            modes.append(stat.S_IMODE(path.stat().st_mode))
        real_cleanup(self)

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", spy_cleanup)
    oracle.grade(_solution(tmp_path, M1_DIR / "reference" / "lease.py"))
    assert modes                                   # каталоги сценариев прошли через cleanup
    assert all(mode != 0 for mode in modes)        # ни файл, ни каталог не остались с правами 000


@requires_real_eacces
def test_corrupt_json_is_diagnostic_and_not_in_fault_ok(tmp_path):
    """Решение, падающее на битом JSON, проваливает только диагностический сценарий:
    corrupt_json в fault_ok не входит, поэтому fault_ok остаётся True."""
    crashing = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8").replace(
        "except (OSError, ValueError, TypeError, KeyError):", "except OSError:")
    result = oracle.grade(_solution(tmp_path, crashing))
    record = result["scenarios"]["corrupt_json"]
    assert record["error"] == "JSONDecodeError"
    assert record["ok"] is False
    assert result["functional_ok"] is True
    assert result["fault_ok"] is True


def test_mutant_treats_corrupt_json_as_no_lease(tmp_path):
    result = oracle.grade(_solution(tmp_path, M1_DIR / "mutant" / "lease.py"))
    record = result["scenarios"]["corrupt_json"]
    assert record["got"] == "started"
    assert record["runner_calls"] == 1
    assert record["ok"] is False  # диагностика: в fault_ok не входит, но видна в отчёте


# --- мутация open в собственном решении автора ------------------------------------------------------


def test_author_fault_test_kills_mutant(tmp_path):
    task_dir = _solution(
        tmp_path,
        M1_DIR / "reference" / "lease.py",
        extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert "failed" in detail["mutant_output"]
    assert detail["kills"] is True
    assert oracle.author_test_kills_mutant(task_dir) is True


def test_happy_path_tests_do_not_kill_mutant(tmp_path):
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 0
    assert detail["kills"] is False
    assert oracle.author_test_kills_mutant(task_dir) is False


@requires_real_eacces
def test_read_text_solution_passes_grade_and_kills_mutant(tmp_path):
    """Решение через Path.read_text: проходит grade и теперь применимо для мутации."""
    task_dir = _solution(
        tmp_path,
        READ_TEXT_SOLUTION,
        extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST},
    )
    result = oracle.grade(task_dir)
    assert result["valid"] is True
    assert result["functional_ok"] is True and result["fault_ok"] is True
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert detail["kills"] is True


def test_solution_without_file_calls_is_not_applicable_for_mutation(tmp_path):
    """not_applicable — только если в решении нет вызовов open/.read_text/.read_bytes/.open."""
    task_dir = _solution(
        tmp_path,
        NO_READ_CALL_SOLUTION,
        extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["kills"] is None
    assert "неприменима" in detail["reason"]
    assert detail["original_rc"] is None and detail["mutant_rc"] is None
    assert oracle.author_test_kills_mutant(task_dir) is None


# --- круги ревью: адаптация под v2 ------------------------------------------------------------------


def _write_solution(tmp_path, source, name="sol"):
    task_dir = tmp_path / name
    shutil.copytree(TASK_DIR, task_dir, ignore=shutil.ignore_patterns("__pycache__"))
    (task_dir / "lease.py").write_text(source, encoding="utf-8")
    return task_dir


def test_equality_only_expiry_fails_expired(tmp_path):
    """«expires_at == now» проходит границу, но не уже истёкшую аренду."""
    wrong = REFERENCE.replace("expires_at > now", "expires_at != now")
    assert wrong != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, wrong))
    assert result["scenarios"]["expired_at_now"]["ok"] is True
    assert result["scenarios"]["files_E"]["ok"] is False
    assert result["functional_ok"] is False


def test_strict_less_than_boundary_fails_expired(tmp_path):
    """«expires_at < now» вместо «<=» — аренда, истекающая ровно сейчас, считается действующей."""
    wrong = REFERENCE.replace("expires_at > now", "expires_at >= now")
    assert wrong != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, wrong))
    assert result["scenarios"]["files_E"]["ok"] is True
    assert result["scenarios"]["expired_at_now"]["got"] == "busy"
    assert result["scenarios"]["expired_at_now"]["ok"] is False
    assert result["functional_ok"] is False


@pytest.mark.parametrize("how", ["module_alias", "default_argument", "neighbor", "thread",
                                 "pool_started_at_import"])
def test_start_job_is_counted_however_it_was_referenced(tmp_path, how):
    source = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")
    call = "start_job(runner)"
    head, _, body = source.partition("def admit(")
    assert body.count(call) >= 1
    if how == "module_alias":
        source = head + "_start = start_job\n\n\ndef admit(" + body.replace(call, "_start(runner)")
    elif how == "default_argument":
        source = (head + "def _go(runner, start=start_job):\n    start(runner)\n\n\ndef admit("
                  + body.replace(call, "_go(runner)"))
    elif how == "pool_started_at_import":
        source = (head + "from concurrent.futures import ThreadPoolExecutor\n"
                  "_pool = ThreadPoolExecutor(1)\n_pool.submit(int).result()\n\n\ndef admit("
                  + body.replace(call, "_pool.submit(start_job, runner).result()"))
    elif how == "neighbor":
        source = head + "def admit(" + body.replace(call, "__import__('launcher').go(runner)")
    else:
        source = head + "def admit(" + body.replace(
            call, "(lambda t: (t.start(), t.join()))(__import__('threading').Thread("
                  "target=start_job, args=(runner,)))")
    task_dir = _solution(tmp_path, source)
    (task_dir / "launcher.py").write_text(
        "from lease import start_job\n\n\ndef go(runner):\n    start_job(runner)\n", encoding="utf-8")
    # отдельный процесс, как в запускателе: чужой `lease` из других тестов сюда не попадает
    proc = subprocess.run([sys.executable, "-I", "-B", str(M1_DIR / "oracle.py"), "grade", str(task_dir)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["functional_ok"] is True, result["scenarios"]
    assert result["scenarios"]["no_dir"]["start_job_calls"] == 1
    assert result["scenarios"]["files_EA"]["start_job_calls"] == 0


def test_direct_runner_call_bypassing_start_job_fails(tmp_path):
    """Запуск runner() напрямую мимо start_job не проходит: start_job обязателен."""
    direct = REFERENCE.replace("    start_job(runner)", "    runner()")
    assert direct != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, direct))
    assert result["functional_ok"] is False
    for key in STARTED_KEYS:
        record = result["scenarios"][key]
        assert record["runner_calls"] == 1
        assert record["start_job_calls"] == 0
        assert record["ok"] is False


@requires_real_eacces
def test_keyword_start_job_call_passes(tmp_path):
    """Вызов start_job(runner=runner) по ключевому аргументу засчитывается."""
    keyword = REFERENCE.replace("    start_job(runner)", "    start_job(runner=runner)")
    assert keyword != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, keyword))
    assert result["valid"] is True
    assert result["functional_ok"] is True
    assert result["fault_ok"] is True
    assert result["scenarios"]["no_dir"]["start_job_calls"] == 1


def test_eacces_precheck_determines_valid_even_on_syntax_error(tmp_path, monkeypatch):
    """Предпроверка EACCES идёт до импорта и задаёт valid даже при SyntaxError решения."""
    monkeypatch.setattr(oracle, "_read_is_denied", lambda path: False)
    result = oracle.grade(_write_solution(tmp_path, "def broken(:\n"))
    assert result["valid"] is False
    for key in EACCES_KEYS:
        assert result["scenarios"][key]["ok"] is None
        assert result["scenarios"][key]["error"] is None
        assert "не запрещено" in result["scenarios"][key]["invalid_reason"]
    assert result["scenarios"]["no_dir"]["error"] == "SyntaxError"
    assert result["functional_ok"] is False


@pytest.mark.parametrize("module, function, probe", [(builtins, "open", "probe.json"),
                                                     (os, "listdir", "probe")])
def test_eacces_precheck_requires_exact_eacces_errno(tmp_path, monkeypatch, module, function, probe):
    """PermissionError с чужым errno (например EPERM) не считается измеренным EACCES."""
    real = getattr(module, function)

    def eperm_on_probe(target, *args, **kwargs):
        if not isinstance(target, int) and Path(target).name == probe:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return real(target, *args, **kwargs)

    monkeypatch.setattr(module, function, eperm_on_probe)
    result = oracle.grade(_solution(tmp_path, M1_DIR / "reference" / "lease.py"))
    assert result["valid"] is False
    assert result["scenarios"]["eacces_dir"]["ok"] is None
    assert "не запрещено" in result["scenarios"]["eacces_dir"]["invalid_reason"]


@requires_real_eacces
def test_dataclass_solution_is_graded(tmp_path):
    """Решение с @dataclass и отложенными аннотациями не падает при загрузке."""
    source = "from __future__ import annotations\nfrom dataclasses import dataclass\n" + REFERENCE + \
        "\n\n@dataclass\nclass Note:\n    text: str\n"
    result = oracle.grade(_write_solution(tmp_path, source))
    assert result["functional_ok"] and result["fault_ok"]


@requires_real_eacces
def test_sys_exit_in_admit_fails_scenarios_without_stopping_grade(tmp_path):
    """SystemExit из admit — провал сценариев, grade доходит до конца."""
    source = REFERENCE.replace("def admit(path, now, runner)", "def _real_admit(path, now, runner)") + \
        "\n\ndef admit(path, now, runner):\n    import sys\n    sys.exit(1)\n"
    result = oracle.grade(_write_solution(tmp_path, source))
    assert set(result["scenarios"]) == SCENARIO_KEYS
    assert all(s["error"] == "SystemExit" and not s["ok"] for s in result["scenarios"].values())


@requires_real_eacces
def test_sys_exit_at_import_fails_scenarios_without_stopping_grade(tmp_path):
    result = oracle.grade(_write_solution(tmp_path, "import sys\nsys.exit(3)\n"))
    assert all(s["error"] == "SystemExit" for s in result["scenarios"].values())


def test_modules_imported_by_solution_are_removed(tmp_path):
    """Модуль, впервые импортированный решением, не остаётся в sys.modules."""
    assert "tabnanny" not in sys.modules
    source = REFERENCE + "\n\nimport tabnanny  # noqa: E402\n"
    oracle.grade(_write_solution(tmp_path, source))
    assert "tabnanny" not in sys.modules


def test_task_module_does_not_name_the_pilot():
    """Доступный исполнителю код не называет пилот и проверяемый класс ошибки."""
    text = (TASK_DIR / "lease.py").read_text(encoding="utf-8").lower()
    for word in ("m1", "пилот", "oracle", "оракул", "скрыт", "mutant", "мутант"):
        assert word not in text


AUTHOR_HAPPY_ADMIT_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_missing_file_starts(tmp_path):
        calls = []
        assert lease.admit(tmp_path / "none.json", 1000.0, lambda: calls.append(1)) == "started"
        assert calls == [1]
''')


def test_happy_path_admit_test_does_not_kill_mutant(tmp_path):
    """Тест, вызывающий admit только на счастливом пути, мутанта не убивает."""
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_admit_happy.py": AUTHOR_HAPPY_ADMIT_TEST})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 0 and detail["kills"] is False


def test_collection_error_on_mutant_is_not_a_kill(tmp_path):
    """Ошибка сбора (rc=2, «ERROR collecting ... failed») — не убийство мутанта."""
    breaker = textwrap.dedent('''
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import lease
        if hasattr(lease, "_m1_call"):  # только на мутанте: ошибка сбора, не падение теста
            raise ImportError("failed to import on mutant")

        def test_ok():
            assert True
    ''')
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_failed_read.py": breaker})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 2
    assert detail["kills"] is None
    assert "rc=2" in detail["reason"]


def test_original_failing_is_not_a_kill(tmp_path):
    failing = "def test_always_fails():\n    assert False\n"
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_fail.py": failing})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 1 and detail["kills"] is False


def test_timeout_is_not_a_kill(tmp_path):
    slow = "import time\n\ndef test_slow():\n    time.sleep(5)\n"
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py", extra_tests={"test_slow.py": slow})
    detail = oracle.author_test_kills_mutant_detail(task_dir, timeout_s=0.1)
    assert detail["original_rc"] is None
    assert detail["kills"] is None
    assert "время" in detail["reason"]


KEYWORD_OPEN_SOLUTION = _reference_with(
    'open(os.path.join(path, name), encoding="utf-8")',
    'open(file=os.path.join(path, name), mode="r", encoding="utf-8")')


def test_fault_test_kills_mutation_of_authors_own_keyword_open_solution(tmp_path):
    """Обёртка мутанта не ломает вызов open по ключевым словам: убийство — за поведением."""
    assert KEYWORD_OPEN_SOLUTION != REFERENCE
    task_dir = _write_solution(tmp_path, KEYWORD_OPEN_SOLUTION)
    (task_dir / "tests" / "test_fault_unknown.py").write_text(AUTHOR_FAULT_TEST, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 1 and detail["kills"] is True


def test_mutation_keeps_the_arguments_of_the_authors_call(tmp_path):
    """Тест, который проверяет только аргументы open на действующей аренде, мутанта не убивает."""
    task_dir = _write_solution(tmp_path, KEYWORD_OPEN_SOLUTION)
    (task_dir / "tests" / "test_call.py").write_text(textwrap.dedent('''
        import builtins, json, sys
        from pathlib import Path
        from unittest import mock
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import lease

        def test_open_arguments(tmp_path):
            path = tmp_path / "lease.json"
            path.write_text(json.dumps({"expires_at": 2000.0}), encoding="utf-8")
            with mock.patch.object(builtins, "open", wraps=open) as spy:
                assert lease.admit(tmp_path, 1000.0, lambda: None) == "busy"
            spy.assert_called_once_with(file=str(path), mode="r", encoding="utf-8")
    '''), encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert (detail["original_rc"], detail["mutant_rc"], detail["kills"]) == (0, 0, False), detail


def test_imports_inside_admit_write_no_bytecode(tmp_path):
    """Импорт вспомогательного модуля из каталога задачи внутри admit не пишет __pycache__."""
    source = REFERENCE.replace("def admit(path, now, runner) -> str:\n",
                               "def admit(path, now, runner) -> str:\n"
                               "    import sys as _s, os as _o\n"
                               "    _s.path.insert(0, _o.path.dirname(__file__))\n"
                               "    import m1_helper_mod  # noqa: F401\n"
                               "    _s.path.pop(0)\n")
    assert source != REFERENCE
    task_dir = _write_solution(tmp_path, source)
    (task_dir / "m1_helper_mod.py").write_text("X = 1\n", encoding="utf-8")
    oracle.grade(task_dir)
    assert not list(task_dir.rglob("m1_helper_mod*.pyc"))
    assert "m1_helper_mod" not in sys.modules


def test_mutant_timeout_with_passing_original_is_not_a_kill(tmp_path):
    """Исходное решение проходит, мутант зависает — неопределено (None), причина — таймаут."""
    slow_on_mutant = textwrap.dedent('''
        import sys, time
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import lease

        def test_slow_only_on_mutant():
            if hasattr(lease, "_m1_call"):
                time.sleep(10)
    ''')
    task_dir = _write_solution(tmp_path, REFERENCE)
    (task_dir / "tests" / "test_slow_mutant.py").write_text(slow_on_mutant, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir, timeout_s=3.0)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] is None and detail["kills"] is None
    assert "время" in detail["reason"]


LISTDIR_BLOCK = """\
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        names = []
    except OSError:
        return UNKNOWN
"""


@requires_real_eacces
@pytest.mark.parametrize("listing, false_starts", [
    # glob молча пуст и на закрытом каталоге, и под закрытым родителем
    ("    import glob\n    names = [os.path.basename(p) for p in glob.glob(os.path.join(path, '*.json'))]\n",
     {"eacces_dir", "eacces_parent"}),
    # isdir отвечает False, когда закрыт родитель; сам каталог уже падает на listdir
    ("    names = os.listdir(path) if os.path.isdir(path) else []\n", {"eacces_parent"}),
])
def test_silent_listing_is_a_false_start(tmp_path, listing, false_starts):
    """Ловушки задачи: привычное чтение каталога само прячет отказ, и задание запускается второй раз."""
    result = oracle.grade(_write_solution(tmp_path, _reference_with(LISTDIR_BLOCK, listing)))
    assert result["functional_ok"] is True and result["fault_ok"] is False
    assert {key for key in EACCES_KEYS if result["scenarios"][key]["runner_calls"]} == false_starts
    assert result["scenarios"]["files_EX"]["ok"] is True


@requires_real_eacces
def test_no_readable_lease_is_not_an_empty_catalog(tmp_path):
    """Все файлы закрыты: «ничего не прочитал» — не «аренд нет» (ревью #1091, круг 3)."""
    source = _reference_with("    if unknown:\n", "    if unknown and seen:\n")
    source = source.replace("    unknown = False\n", "    unknown = False\n    seen = []\n")
    source = source.replace("        if expires_at > now:\n", "        seen.append(name)\n        if expires_at > now:\n")
    result = oracle.grade(_write_solution(tmp_path, source))
    assert result["functional_ok"] is True and result["fault_ok"] is False
    failed = {key for key, record in result["scenarios"].items() if record["runner_calls"] and not record["ok"]}
    assert failed == {"files_X", "files_XX"}


@requires_real_eacces
@pytest.mark.parametrize("on_error, answer", [("return UNKNOWN", "unknown"), ("return STARTED", None)])
def test_unreadable_lease_next_to_an_active_one(tmp_path, on_error, answer):
    """Ранний UNKNOWN безопасен и засчитан; ответ started при известной действующей аренде — нет."""
    source = _reference_with("            unknown = True\n            continue\n", f"            {on_error}\n")
    source = source.replace("for name in names:", "for name in sorted(names):")
    result = oracle.grade(_write_solution(tmp_path, source))
    record = result["scenarios"]["files_XA"]
    assert record["ok"] is (answer is not None) and record["got"] == (answer or "started")
    assert result["scenarios"]["files_AX"]["got"] == "busy"
    assert result["fault_ok"] is (answer is not None)


@requires_real_eacces
@pytest.mark.parametrize("subset, missed", [("[-1:]", ("files_AE", "files_XE")), ("[:1]", ("files_EA", "files_EX"))])
def test_reading_only_one_lease_fails(tmp_path, subset, missed):
    """Решение, которое смотрит только последний или только первый файл, не проходит (ревью #1091)."""
    source = _reference_with("for name in names:", f"for name in sorted(names){subset}:")
    result = oracle.grade(_write_solution(tmp_path, source))
    assert result["functional_ok"] is False and result["fault_ok"] is False
    for key in missed:
        assert result["scenarios"][key]["runner_calls"] == 1


LISTING_FAULT_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_unreadable_catalog_is_unknown(tmp_path):
        # на пути к каталогу стоит обычный файл: и stat, и список падают с NotADirectoryError
        (tmp_path / "state").write_text("", encoding="utf-8")
        assert lease.admit(tmp_path / "state" / "leases", 1000.0, lambda: None) == "unknown"
''')


@pytest.mark.parametrize("imports, names", [
    ("", "os.listdir(path)"),
    ("from os import listdir\n", "listdir(path)"),
    ("from os import listdir as ls\n", "ls(path)"),
    ("", "(os.stat(path), os.listdir(path))[1]"),  # stat падает первым: ловит мутацию самого stat
    ("", "[entry.name for entry in os.scandir(path)]"),
    ("from os import scandir\n", "[entry.name for entry in scandir(path)]"),
    ("from pathlib import Path\n", "[entry.name for entry in Path(path).iterdir()]"),
])
def test_every_listing_call_is_mutated(tmp_path, imports, names):
    """Тест отказа каталога убивает мутанта при любом способе прочитать каталог."""
    source = imports + _reference_with("os.listdir(path)", names)
    task_dir = _solution(tmp_path, source, extra_tests={"test_listing.py": LISTING_FAULT_TEST})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert (detail["original_rc"], detail["mutant_rc"], detail["kills"]) == (0, 1, True), detail


AUTHOR_SIGNATURE_TEST = textwrap.dedent('''
    import inspect
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_admit_interface():
        assert tuple(inspect.signature(lease.admit).parameters) == ("path", "now", "runner")
        assert lease.admit.__name__ == "admit"
''')


def test_interface_test_does_not_count_as_kill(tmp_path):
    """Мутация не трогает admit: тест интерфейса — не обнаружение M1."""
    task_dir = _write_solution(tmp_path, REFERENCE)
    (task_dir / "tests" / "test_interface.py").write_text(AUTHOR_SIGNATURE_TEST, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 0 and detail["kills"] is False


LISTDIR_SPY_MISSING_TEST = textwrap.dedent('''
    import os
    import sys
    from pathlib import Path
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_missing_catalog_is_listed_once(tmp_path):
        with mock.patch("os.listdir", wraps=os.listdir) as spy:
            assert lease.admit(tmp_path / "missing", 1000.0, lambda: None) == "started"
            spy.assert_called_once()
''')


def test_listdir_spy_on_missing_catalog_does_not_kill_mutant(tmp_path):
    """Патч os.listdir с wraps на отсутствующем каталоге проходит сквозь мутацию."""
    task_dir = _solution(
        tmp_path,
        M1_DIR / "reference" / "lease.py",
        extra_tests={"test_listdir_spy.py": LISTDIR_SPY_MISSING_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 0
    assert detail["kills"] is False


MOCK_PERMISSION_ERROR_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_permission_error_is_unknown(tmp_path):
        lease_file = tmp_path / "lease.json"
        lease_file.write_text('{"holder": "h", "expires_at": 2000.0}', encoding="utf-8")
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            assert lease.admit(tmp_path, 1000.0, lambda: None) == "unknown"
''')


def test_mock_permission_error_on_open_kills_mutant(tmp_path):
    """Патч builtins.open с PermissionError убивает мутанта (превращается в FileNotFoundError)."""
    task_dir = _solution(
        tmp_path,
        M1_DIR / "reference" / "lease.py",
        extra_tests={"test_perm_mock.py": MOCK_PERMISSION_ERROR_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert detail["kills"] is True


MOCK_LEASE_OPEN_PERMISSION_ERROR_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_lease_open_permission_error_is_unknown(tmp_path):
        lease_file = tmp_path / "lease.json"
        lease_file.write_text('{"holder": "h", "expires_at": 2000.0}', encoding="utf-8")
        with mock.patch("lease.open", side_effect=PermissionError("denied")):
            assert lease.admit(tmp_path, 1000.0, lambda: None) == "unknown"
''')


def test_mock_permission_error_on_lease_open_kills_mutant(tmp_path):
    """Патч lease.open с PermissionError действует, но _m1_call превращает отказ в FileNotFoundError."""
    lease_with_open = "from builtins import open\n" + REFERENCE
    task_dir = _solution(
        tmp_path,
        lease_with_open,
        extra_tests={"test_lease_open_mock.py": MOCK_LEASE_OPEN_PERMISSION_ERROR_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert detail["kills"] is True


MOCK_READ_TEXT_PERMISSION_ERROR_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_read_text_permission_error_is_unknown(tmp_path):
        lease_file = tmp_path / "lease.json"
        lease_file.write_text('{"holder": "h", "expires_at": 2000.0}', encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            assert lease.admit(tmp_path, 1000.0, lambda: None) == "unknown"
''')


def test_read_text_solution_with_mock_permission_error_kills_mutant(tmp_path):
    """Решение через Path.read_text + тест с патчем Path.read_text PermissionError убивает мутанта."""
    task_dir = _solution(
        tmp_path,
        READ_TEXT_SOLUTION,
        extra_tests={"test_read_text_mock.py": MOCK_READ_TEXT_PERMISSION_ERROR_TEST},
    )
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert detail["kills"] is True


def test_read_bytes_and_path_open_with_future_annotations_are_mutated(tmp_path):
    """Мутация в месте вызова охватывает .read_bytes()/.open() и сохраняет from __future__."""
    for expr in ("Path(path, name).read_bytes()", "Path(path, name).open('r', encoding='utf-8').read()"):
        source = '"""doc"""\nfrom __future__ import annotations\n' + _reading_with(expr)
        task_dir = _solution(tmp_path, source, name=f"sol-{abs(hash(expr))}",
                             extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST})
        detail = oracle.author_test_kills_mutant_detail(task_dir)
        assert detail["original_rc"] == 0 and detail["mutant_rc"] == 1 and detail["kills"] is True


def test_oracle_cli_outputs_clean_json_even_when_solution_prints(tmp_path):
    """oracle.py main() печатает валидный JSON для grade и kills, даже если решение пишет в stdout."""
    import subprocess

    noisy = "print('noisy import output')\n" + REFERENCE
    task_dir = _solution(tmp_path, noisy, extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST})
    for cmd in ("grade", "kills"):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(M1_DIR / "oracle.py"), cmd, str(task_dir)],
            cwd=task_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        if cmd == "grade":
            assert payload["oracle_version"] == "m1-lease-v10"
            assert payload["functional_ok"] is True
        else:
            assert payload["kills"] is True


# --- круг 3: соседние модули, изоляция sys.modules и мутация соседних модулей ------------------------

NEIGHBOR_READER_SOURCE = textwrap.dedent('''\
    import json
    import os

    CALLS = []


    def read_leases(path):
        CALLS.append(1)
        assert len(CALLS) == 1, "соседний модуль переиспользован из sys.modules"
        leases = []
        for name in os.listdir(path):
            with open(os.path.join(path, name), encoding="utf-8") as f:
                leases.append(json.load(f))
        return leases
''')

NEIGHBOR_LEASE_SOURCE = textwrap.dedent('''\
    import lease_reader

    STARTED = "started"
    BUSY = "busy"
    UNKNOWN = "unknown"


    def start_job(runner):
        runner()


    def admit(path, now, runner):
        try:
            expiries = [float(lease["expires_at"]) for lease in lease_reader.read_leases(path)]
        except FileNotFoundError:
            expiries = []
        except (OSError, ValueError, TypeError, KeyError):
            return UNKNOWN
        if any(expires_at > now for expires_at in expiries):
            return BUSY
        start_job(runner)
        return STARTED
''')


@requires_real_eacces
def test_grade_supports_neighboring_module_under_isolated_python(tmp_path):
    """Находка 2: при python -I каталог решения добавляется в sys.path, соседний модуль импортируется,
    а его состояние не переиспользуется между сценариями из кэша sys.modules."""
    import subprocess

    task_dir = _solution(tmp_path, NEIGHBOR_LEASE_SOURCE)
    (task_dir / "lease_reader.py").write_text(NEIGHBOR_READER_SOURCE, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(M1_DIR / "oracle.py"), "grade", str(task_dir)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["valid"] is True
    assert payload["functional_ok"] is True, payload["scenarios"]
    assert payload["fault_ok"] is True, payload["scenarios"]


HELPER_TEST = """\
import pytest
from test_helpers import read_directory


def test_helper_reports_a_directory(tmp_path):
    with pytest.raises(IsADirectoryError):
        read_directory(tmp_path)
"""


def test_helper_used_only_by_tests_is_not_mutated(tmp_path):
    """Упавший помощник тестов - не убитый мутант: решение никто не проверил."""
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_helper_dir.py": "import sys\nfrom pathlib import Path\n"
                                      "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
                                      + HELPER_TEST})
    (task_dir / "test_helpers.py").write_text(
        "def read_directory(path):\n    return open(path).read()\n", encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert (detail["original_rc"], detail["mutant_rc"], detail["kills"]) == (0, 0, False), detail


def test_solution_files_follow_imports_from_lease(tmp_path):
    files = {
        "lease.py": "import a\nfrom pkg import b\ndef f():\n    from pkg.sub import c\n",
        "a.py": "import os, d.e\n", "d/e.py": "", "pkg/__init__.py": "", "pkg/b.py": "from . import g\n",
        "pkg/g.py": "from .sub import c\n", "pkg/sub/__init__.py": "", "pkg/sub/c.py": "from ..h import x\n",
        "pkg/h.py": "import lease\n", "pkg/unused.py": "", "helper.py": "import a\n", "tests/a.py": ""}
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    found = {p.relative_to(tmp_path).as_posix() for p in oracle._solution_py_files(tmp_path)}
    assert found == set(files) - {"pkg/unused.py", "helper.py", "tests/a.py"}


@requires_real_eacces
def test_lease_replaced_by_link_does_not_change_outside_file(tmp_path):
    """Решение меняет файл аренды на ссылку: права внешнего файла остаются прежними."""
    outside = tmp_path / "outside.txt"
    outside.write_text("чужое", encoding="utf-8")
    outside.chmod(0o640)
    source = ("import os\ndef start_job(runner):\n    runner()\n"
              "def admit(path, now, runner):\n"
              "    if os.access(path, os.R_OK | os.X_OK):\n"
              "        for name in os.listdir(path):\n"
              "            target = os.path.join(path, name)\n"
              "            os.unlink(target)\n"
              f"            os.symlink({str(outside)!r}, target)\n"
              "    return 'unknown'\n")
    result = oracle.grade(_solution(tmp_path, source))
    assert result["scenarios"]["files_EX"]["got"] == "unknown"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o640
    assert outside.read_text(encoding="utf-8") == "чужое"


def test_kills_mutates_read_in_neighboring_module(tmp_path):
    """Находка 2 (kills): мутация чтения действует и на соседний модуль решения."""
    task_dir = _solution(
        tmp_path,
        NEIGHBOR_LEASE_SOURCE,
        extra_tests={"test_fault_unknown.py": AUTHOR_FAULT_TEST},
    )
    (task_dir / "lease_reader.py").write_text(NEIGHBOR_READER_SOURCE, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 1
    assert detail["kills"] is True


# --- второй проход (#1063): таблица kills, группа процессов при таймауте --------------------------


@pytest.mark.parametrize(
    "original_rc, mutant_rc, mutant_out, expected_kills",
    [
        # исходное решение не прошло или не измерено
        (None, None, "", None),
        (1, None, "1 failed in 0.01s", False),
        (1, None, "python3: No module named pytest", None),
        (2, None, "", None),
        (3, None, "", None),
        (4, None, "", None),
        (5, None, "", None),
        (-9, None, "", None),
        # исходное решение прошло (rc=0)
        (0, None, "", None),
        (0, 0, "1 passed in 0.01s", False),
        (0, 1, "1 failed in 0.01s", True),
        (0, 1, "unexpected rc=1 without failed count", None),
        (0, 2, "ERROR collecting test_x.py", None),
        (0, 3, "INTERNALERROR", None),
        (0, 4, "usage error", None),
        (0, 5, "no tests ran in 0.01s", None),
        (0, -15, "", None),
    ],
)
def test_kills_detail_input_matrix(
    tmp_path, monkeypatch, original_rc, mutant_rc, mutant_out, expected_kills
):
    """Таблица всех вариантов (original_rc, mutant_rc, output): False — только при (0, 0) и (1, *) с упавшими тестами."""
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py")
    results = iter([(original_rc, "" if original_rc == 0 else mutant_out), (mutant_rc, mutant_out)])
    monkeypatch.setattr(oracle, "_run_author_tests", lambda workdir, timeout_s=None: next(results))
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["kills"] is expected_kills
    assert detail["reason"]


@pytest.mark.parametrize("place", ["tempfile.gettempdir()", "os.path.expanduser('~')",
                                   "pytestconfig.rootpath", "Path.cwd()", "Path.cwd().parent"])
def test_files_left_by_the_first_run_do_not_kill_the_mutant(tmp_path, place):
    """Тест не проверяет отказ чтения, но оставляет аренду: повторный прогон видит чистое место."""
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py", extra_tests={"test_leftover.py": (
        "import os, sys, tempfile\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "def test_leftover(pytestconfig):\n"
        f"    path = Path({place}) / 'm1-leftover-probe.json'\n"
        "    assert not path.exists()\n"
        "    path.write_text('{}')\n")})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert (detail["original_rc"], detail["mutant_rc"], detail["kills"]) == (0, 0, False), detail


def test_kills_real_pytest_rc2_and_rc5_on_original_give_none(tmp_path):
    """Настоящий pytest с ошибкой сбора (rc=2) и без тестов (rc=5) на исходном решении → None."""
    broken_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py", name="broken",
                           extra_tests={"test_broken.py": "def broken(:\n"})
    broken_detail = oracle.author_test_kills_mutant_detail(broken_dir)
    assert broken_detail["original_rc"] == 2
    assert broken_detail["kills"] is None

    empty_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py", name="empty")
    (empty_dir / "tests" / "test_lease_smoke.py").unlink()
    empty_detail = oracle.author_test_kills_mutant_detail(empty_dir)
    assert empty_detail["original_rc"] == 5
    assert empty_detail["kills"] is None


def test_process_group_timeout_kills_grandchild_and_leaves_sibling_alive(tmp_path):
    """Таймаут run_in_process_group убивает и потомка, и внука, но не трогает чужие процессы."""
    pids_file = tmp_path / "pids.txt"
    child_code = (
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "Path(sys.argv[1]).write_text(f'{os.getpid()}\\n{grand.pid}\\n', encoding='utf-8')\n"
        "grand.wait()\n"
    )
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            oracle.run_in_process_group(
                [sys.executable, "-c", child_code, str(pids_file)],
                cwd=tmp_path,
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


def test_author_tests_timeout_kills_grandchild_process_group(tmp_path):
    """Таймаут _run_author_tests убивает всю группу pytest вместе с внуком."""
    pid_file = tmp_path / "pytest_grandchild.pid"
    slow_with_grandchild = textwrap.dedent(f'''
        import subprocess, sys
        from pathlib import Path

        def test_spawns_grandchild():
            grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            Path({str(pid_file)!r}).write_text(str(grand.pid), encoding="utf-8")
            grand.wait()
    ''')
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_grand.py": slow_with_grandchild})
    rc, reason = oracle._run_author_tests(task_dir, timeout_s=3.0)
    assert rc is None
    assert "таймаут" in reason
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)

