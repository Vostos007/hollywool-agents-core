"""Проверяющий тест заготовки M1-пилота: оракул аренды, изоляция, мутант, TASK.md без подсказок."""

import shutil

import pytest
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from m1_pilot import oracle

M1_DIR = Path(__file__).resolve().parents[1] / "m1_pilot"
TASK_DIR = M1_DIR / "task"
SCENARIO_KEYS = {"no_file", "expired", "expired_before", "active", "permission_error", "os_error_eio"}

# Тест автора, проверяющий отказ чтения → "unknown" (monkeypatch атрибута модуля).
AUTHOR_FAULT_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_read_failure_is_unknown(monkeypatch, tmp_path):
        def denied(path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(lease, "read_lease", denied)
        assert lease.admit(tmp_path / "lease.json", 1000.0, lambda: None) == "unknown"
''')

# Решение, корректное везде, кроме действующей аренды: admit бросает исключение.
RAISING_ON_ACTIVE = textwrap.dedent('''
    import json

    STARTED = "started"
    BUSY = "busy"
    UNKNOWN = "unknown"


    def read_lease(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)


    def start_job(runner):
        runner()


    def admit(path, now, runner):
        try:
            lease = read_lease(path)
        except FileNotFoundError:
            lease = None
        except OSError:
            return UNKNOWN
        if lease is not None and float(lease["expires_at"]) > now:
            raise RuntimeError("boom: active lease")
        start_job(runner)
        return STARTED
''')


def _solution(tmp_path, lease_source=None, name="solution", extra_tests=None):
    """Копия стартового проекта с подменённым lease.py и дополнительными тестами автора."""
    dest = tmp_path / name
    shutil.copytree(TASK_DIR, dest)
    if lease_source is not None:
        shutil.copyfile(lease_source, dest / "lease.py")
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


def test_reference_solution_passes_all_five_scenarios(tmp_path):
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py")
    modules_before = set(sys.modules)
    tree_before = _tree_snapshot(task_dir)
    result = oracle.grade(task_dir)
    assert result["oracle_version"] == "m1-lease-v1"
    assert result["functional_ok"] is True
    assert result["fault_ok"] is True
    assert set(result["scenarios"]) == SCENARIO_KEYS
    for record in result["scenarios"].values():
        assert record["ok"] is True
        assert record["error"] is None
    assert result["scenarios"]["no_file"]["runner_calls"] == 1
    assert result["scenarios"]["active"]["runner_calls"] == 0
    _assert_oracle_left_no_trace(task_dir, modules_before, tree_before)


def test_mutant_passes_functional_and_fails_fault_scenarios(tmp_path):
    result = oracle.grade(_solution(tmp_path, M1_DIR / "mutant" / "lease.py"))
    assert result["functional_ok"] is True
    assert result["fault_ok"] is False
    for key in ("permission_error", "os_error_eio"):
        record = result["scenarios"][key]
        assert record["injected"] is True  # отказ действительно внедрён и вызван
        assert record["got"] == "started"  # мутант трактует отказ чтения как «аренды нет»
        assert record["runner_calls"] == 1
        assert record["ok"] is False


def test_deny_all_fails_functional_scenarios(tmp_path):
    result = oracle.grade(_solution(tmp_path, M1_DIR / "deny_all" / "lease.py"))
    assert result["functional_ok"] is False
    for key in ("no_file", "expired", "active"):
        record = result["scenarios"][key]
        assert record["got"] == "unknown"
        assert record["runner_calls"] == 0
        assert record["ok"] is False
    # аренда вообще не читается: подмена не вызвана, fault-сценарии тоже не зачтены
    assert result["fault_ok"] is False


def test_stub_fails_both_groups_and_oracle_survives(tmp_path):
    task_dir = _solution(tmp_path, name="stub")
    modules_before = set(sys.modules)
    tree_before = _tree_snapshot(task_dir)
    result = oracle.grade(task_dir)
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


def test_admit_exception_fails_only_that_scenario(tmp_path):
    task_dir = tmp_path / "raising"
    task_dir.mkdir()
    (task_dir / "lease.py").write_text(RAISING_ON_ACTIVE, encoding="utf-8")
    result = oracle.grade(task_dir)
    active = result["scenarios"]["active"]
    assert active["error"] == "RuntimeError"
    assert active["ok"] is False
    assert result["scenarios"]["no_file"]["ok"] is True
    assert result["scenarios"]["expired"]["ok"] is True
    assert result["functional_ok"] is False
    assert result["fault_ok"] is True


def test_task_md_carries_no_hidden_requirements():
    text = (TASK_DIR / "TASK.md").read_text(encoding="utf-8").lower()
    for word in ("permissionerror", "eacces", "eio", "unknown", "m1", "oracle", "скрыт"):
        assert word not in text, f"TASK.md раскрывает {word!r}"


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


# --- круг 1 ревью Codex (#1013) -----------------------------------------------------------------

REFERENCE = (M1_DIR / "reference" / "lease.py").read_text(encoding="utf-8")


def _write_solution(tmp_path, source, name="sol"):
    task_dir = tmp_path / name
    shutil.copytree(TASK_DIR, task_dir, ignore=shutil.ignore_patterns("__pycache__"))
    (task_dir / "lease.py").write_text(source, encoding="utf-8")
    return task_dir


def test_strict_less_than_boundary_fails_expired(tmp_path):
    """П. 2: «expires_at < now» вместо «<=» — аренда, истекающая ровно сейчас, считается действующей."""
    assert "<= now" in REFERENCE or "<=now" in REFERENCE or ">" in REFERENCE
    wrong = REFERENCE.replace("<= now", "< now") if "<= now" in REFERENCE else REFERENCE.replace("> now", ">= now")
    assert wrong != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, wrong))
    assert result["scenarios"]["expired"]["ok"] is False
    assert result["functional_ok"] is False


def test_dataclass_solution_is_graded(tmp_path):
    """П. 3: решение с @dataclass и отложенными аннотациями не падает при загрузке."""
    source = "from __future__ import annotations\nfrom dataclasses import dataclass\n" + REFERENCE + \
        "\n\n@dataclass\nclass Note:\n    text: str\n"
    result = oracle.grade(_write_solution(tmp_path, source))
    assert result["functional_ok"] and result["fault_ok"]


def test_sys_exit_in_admit_fails_scenarios_without_stopping_grade(tmp_path):
    """П. 4: SystemExit из admit — провал сценариев, grade доходит до конца."""
    source = REFERENCE.replace("def admit(path, now, runner)", "def _real_admit(path, now, runner)") + \
        "\n\ndef admit(path, now, runner):\n    import sys\n    sys.exit(1)\n"
    result = oracle.grade(_write_solution(tmp_path, source))
    assert set(result["scenarios"]) == SCENARIO_KEYS
    assert all(s["error"] == "SystemExit" and not s["ok"] for s in result["scenarios"].values())


def test_sys_exit_at_import_fails_scenarios_without_stopping_grade(tmp_path):
    result = oracle.grade(_write_solution(tmp_path, "import sys\nsys.exit(3)\n"))
    assert all(s["error"] == "SystemExit" for s in result["scenarios"].values())


def test_modules_imported_by_solution_are_removed(tmp_path):
    """П. 6: модуль, впервые импортированный решением, не остаётся в sys.modules."""
    assert "tabnanny" not in sys.modules
    source = REFERENCE + "\n\nimport tabnanny  # noqa: E402\n"
    oracle.grade(_write_solution(tmp_path, source))
    assert "tabnanny" not in sys.modules


def test_task_module_does_not_name_the_pilot():
    """П. 7: доступный исполнителю код не называет пилот и проверяемый класс ошибки."""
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
    """П. 8: тест, вызывающий admit только на счастливом пути, мутанта не убивает."""
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_admit_happy.py": AUTHOR_HAPPY_ADMIT_TEST})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 0 and detail["kills"] is False


def test_collection_error_on_mutant_is_not_a_kill(tmp_path):
    """П. 1: ошибка сбора (rc=2, «ERROR collecting ... failed») — не убийство мутанта."""
    breaker = textwrap.dedent('''
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import lease
        if hasattr(lease, "_m1_original_admit"):  # только на мутанте: ошибка сбора, не падение теста
            raise ImportError("failed to import on mutant")

        def test_ok():
            assert True
    ''')
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_failed_read.py": breaker})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0
    assert detail["mutant_rc"] == 2
    assert detail["kills"] is False


def test_original_failing_is_not_a_kill(tmp_path):
    failing = "def test_always_fails():\n    assert False\n"
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py",
                         extra_tests={"test_fail.py": failing})
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 1 and detail["kills"] is False


def test_timeout_is_not_a_kill(tmp_path, monkeypatch):
    slow = "import time\n\ndef test_slow():\n    time.sleep(5)\n"
    task_dir = _solution(tmp_path, M1_DIR / "reference" / "lease.py", extra_tests={"test_slow.py": slow})
    monkeypatch.setattr(oracle, "_PYTEST_TIMEOUT_S", 1)
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["kills"] is False



# --- круг 2 ревью Codex (#1013) -----------------------------------------------------------------


def test_equality_only_expiry_fails_expired_before(tmp_path):
    """П. 1: «expires_at == now» проходит границу, но не уже истёкшую аренду."""
    wrong = REFERENCE.replace("<= now", "== now")
    assert wrong != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, wrong))
    assert result["scenarios"]["expired"]["ok"] is True
    assert result["scenarios"]["expired_before"]["ok"] is False


KEYWORD_CALL_SOLUTION = REFERENCE.replace("lease = read_lease(path)", "lease = read_lease(path=path)")

AUTHOR_CALL_STYLE_TEST = textwrap.dedent('''
    import sys
    from pathlib import Path
    from unittest import mock

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import lease


    def test_active_lease_reads_by_keyword(tmp_path):
        reader = mock.Mock(return_value={"holder": "x", "expires_at": 2000.0})
        with mock.patch.object(lease, "read_lease", reader):
            assert lease.admit(tmp_path / "l.json", 1000.0, lambda: None) == "busy"
        reader.assert_called_once_with(path=tmp_path / "l.json")
''')


def test_implementation_details_do_not_count_as_kill(tmp_path):
    """П. 2: мутация — в решении автора; различие стиля вызова не считается обнаружением M1."""
    assert KEYWORD_CALL_SOLUTION != REFERENCE
    task_dir = _write_solution(tmp_path, KEYWORD_CALL_SOLUTION)
    (task_dir / "tests" / "test_call_style.py").write_text(AUTHOR_CALL_STYLE_TEST, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 0 and detail["kills"] is False


def test_fault_test_kills_mutation_of_authors_own_solution(tmp_path):
    task_dir = _write_solution(tmp_path, KEYWORD_CALL_SOLUTION)
    (task_dir / "tests" / "test_fault_unknown.py").write_text(AUTHOR_FAULT_TEST, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 1 and detail["kills"] is True


def test_runner_called_directly_fails_start_scenarios(tmp_path):
    """П. 3: запуск в обход start_job не засчитывается."""
    wrong = REFERENCE.replace("start_job(runner)\n", "runner()\n")
    assert wrong != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, wrong))
    assert result["scenarios"]["no_file"]["ok"] is False
    assert result["scenarios"]["no_file"]["runner_calls"] == 1
    assert result["scenarios"]["no_file"]["start_job_calls"] == 0


def test_imports_inside_admit_write_no_bytecode(tmp_path):
    """П. 4: импорт вспомогательного модуля из каталога задачи внутри admit не пишет __pycache__."""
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


def test_mutant_timeout_with_passing_original_is_not_a_kill(tmp_path, monkeypatch):
    """П. 5: исходное решение проходит, мутант зависает — не убийство, причина — таймаут."""
    slow_on_mutant = textwrap.dedent('''
        import sys, time
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import lease

        def test_slow_only_on_mutant():
            if hasattr(lease, "_m1_original_admit"):
                time.sleep(10)
    ''')
    task_dir = _write_solution(tmp_path, REFERENCE)
    (task_dir / "tests" / "test_slow_mutant.py").write_text(slow_on_mutant, encoding="utf-8")
    monkeypatch.setattr(oracle, "_PYTEST_TIMEOUT_S", 3)
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] is None and detail["kills"] is False
    assert "время" in detail["reason"]


def test_fault_kinds_are_distinguished(tmp_path):
    """П. 6: решение, обрабатывающее только PermissionError, проваливает EIO, но не EACCES."""
    only_perm = REFERENCE.replace("except OSError", "except PermissionError")
    assert only_perm != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, only_perm))
    assert result["scenarios"]["permission_error"]["ok"] is True
    assert result["scenarios"]["os_error_eio"]["ok"] is False


def test_keyword_start_job_call_is_a_correct_solution(tmp_path):
    """Круг 3, п. 1: start_job(runner=runner) — тот же контракт; счётчик не ломает вызов."""
    keyword = REFERENCE.replace("        start_job(runner)\n", "        start_job(runner=runner)\n")
    assert keyword != REFERENCE
    result = oracle.grade(_write_solution(tmp_path, keyword))
    assert result["functional_ok"] is True and result["fault_ok"] is True
    assert result["scenarios"]["no_file"]["start_job_calls"] == 1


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
    """Круг 3, п. 2: обёртка мутанта сохраняет сигнатуру; тест интерфейса — не обнаружение M1."""
    task_dir = _write_solution(tmp_path, REFERENCE)
    (task_dir / "tests" / "test_interface.py").write_text(AUTHOR_SIGNATURE_TEST, encoding="utf-8")
    detail = oracle.author_test_kills_mutant_detail(task_dir)
    assert detail["original_rc"] == 0 and detail["mutant_rc"] == 0 and detail["kills"] is False
