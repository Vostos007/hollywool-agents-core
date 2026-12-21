"""Общий мотор обёртки hw-run (tools/hw-run/wrap) и входы плагина Claude Code.

Мотор один; входы в tools/claude-plugins/hw-run/scripts — тонкие слои над ним.
Тесты зовут их так же, как плагин (отдельный процесс, JSON на stdout), и так же,
 как ядро (загрузка по пути). Задания hw-run — фикстуры в tmp_path, hw-run на PATH
фейковый (tests/test_hw_run_plugin.py). Все имена и значения вымышленные.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Barrier

import pytest

from test_hw_run_plugin import (  # noqa: F401 — фикстуры и помощники плагина
    REPO_ROOT, fake_hw, load_view_module, make_job, run_view, write_meta)

PLUGIN_SCRIPTS = REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts"
WRAP = REPO_ROOT / "tools" / "hw-run" / "wrap"
MOTORS = ("hw_run_view", "hw_run_state", "hw_run_classify")
# Всё, что разрешено определять входу: найти мотор, загрузить его, переэкспортировать.
_ENTRY_OWN_FUNCTIONS = {"_wrap_dir", "_load", "__getattr__"}
# Оболочка → (переменная сессии, префикс владельца); порядок — приоритет (ADR 0005).
SHELLS = (
    ("CLAUDE_CODE_SESSION_ID", "claude"),
    ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    ("CODEX_THREAD_ID", "codex"),
    ("CODEX_SESSION_ID", "codex"),
    ("ORCA_AGENT_SESSION_ID", "orca"),
)
_SESSION_VARS = tuple(name for name, _ in SHELLS)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _no_shell_session(monkeypatch: pytest.MonkeyPatch) -> None:
    # Под Orca auto_owner берёт владельца из профиля Orca, а не из переменных
    # оболочки, — без очистки этих имён тест видит сессию запустившего агента.
    for name in ("HW_RUN_OWNER", *_SESSION_VARS,
                 "ORCA_USER_DATA_PATH", "ORCA_AGENT_SESSION_ID", "ORCA_STRUCTURED_SESSION"):
        monkeypatch.delenv(name, raising=False)


def test_explicit_owner_persists_in_meta(fake_hw, monkeypatch):
    _no_shell_session(monkeypatch)
    monkeypatch.setenv('ANTIGRAVITY_CONVERSATION_ID', 'ambient')
    monkeypatch.setenv('HW_FAKE_FINAL_ONLY', '1')
    monkeypatch.setenv('HW_FAKE_SLEEP', '0')
    p = run_view('start', '--', 'task', '--agent', 'fake-agent', '--owner', 'codex:delegated', 'hello')
    assert p.returncode == 0, p.stderr + p.stdout
    job = json.loads(p.stdout)['job_id']
    meta = json.loads((fake_hw.parent / '.local/state/hw-run/wrap' / (job + '.meta.json')).read_text())
    assert meta['owner'] == 'codex:delegated'


@pytest.mark.parametrize('explicit', [True, False])
def test_empty_owner_refused_by_wrapper_and_core(fake_hw, monkeypatch, explicit):
    _no_shell_session(monkeypatch)
    monkeypatch.setenv('ANTIGRAVITY_CONVERSATION_ID', 'ambient')
    if explicit:
        monkeypatch.setenv('HW_RUN_OWNER', 'codex:valid')
    else:
        monkeypatch.setenv('HW_RUN_OWNER', '')
    launcher = fake_hw.parent / 'bin' / 'hw-run'
    launcher.unlink()
    launcher.symlink_to(REPO_ROOT / 'bin/hw-run')
    owner_args = ['--owner', ''] if explicit else []
    core = subprocess.run([str(launcher), 'task', '--agent', 'glm-pi', *owner_args, 'hello'],
                          capture_output=True, text=True)
    wrapper = run_view('start', '--', 'task', '--agent', 'glm-pi', *owner_args, 'hello')
    assert core.returncode == wrapper.returncode == 2, (core.stdout, wrapper.stdout, wrapper.stderr)
    assert 'owner' in core.stdout and 'owner' in wrapper.stdout


def test_shim_and_redact_share_objects_without_sys_path(tmp_path):
    script = '''
import importlib.util, sys
from pathlib import Path
shim_path, redact_path, job = sys.argv[1:]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
shim = load('shim_by_path', shim_path)
redact = load('redact_by_path', redact_path)
assert shim.ViewError is redact.ViewError
assert shim.redact is redact.redact
assert shim.safe_fields({'state': 'done'}, job)['category'] == 'ok'
'''
    job = 'job-20260101T000001-aaaaaa'
    folder = tmp_path / 'jobs' / job
    folder.mkdir(parents=True)
    (folder / 'status.json').write_text(json.dumps({'state': 'done', 'rc': 0}))
    (folder / 'result.json').write_text(json.dumps({'job_id': job, 'status': 'ok', 'rc': 0, 'answer': 'done'}))
    env = {**os.environ, 'HW_RUN_JOBS': str(tmp_path / 'jobs'), 'XDG_STATE_HOME': str(tmp_path / 'state')}
    p = subprocess.run([sys.executable, '-c', script, str(PLUGIN_SCRIPTS / 'hw_run_view.py'),
                        str(REPO_ROOT / 'tools/hw-run/hw_redact.py'), job],
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr


# --- одноразовый нативный ребёнок AGY --------------------------------------------

_AGY_CHILD = "00000000-0000-0000-0000-000000000001"
_AGY_OTHER_CHILD = "00000000-0000-0000-0000-000000000002"
_AGY_INTENT = "task --agent fake-agent --task-id same-task --owner agy:delegated -- 'private brief'"
_AGY_START = ("start", "--agy-courier-once", "--stdin")


@pytest.fixture
def agy_child(fake_hw, tmp_path, monkeypatch):
    _no_shell_session(monkeypatch)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", _AGY_CHILD)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("HW_FAKE_FINAL_ONLY", "1")
    monkeypatch.setenv("HW_FAKE_SLEEP", "0")
    return fake_hw


def _task_calls(tmp_path):
    log = tmp_path / "fake_calls.log"
    return [line for line in log.read_text().splitlines() if line.startswith("task ")] if log.exists() else []


def test_agy_start_is_reserved_per_child_not_per_task_or_forwarded_owner(agy_child, tmp_path, monkeypatch):
    first = run_view(*_AGY_START, input=_AGY_INTENT)
    assert first.returncode == 0, first.stderr + first.stdout
    first_id = json.loads(first.stdout)["job_id"]
    request = json.loads((agy_child / first_id / "request.json").read_text())
    assert (request["task_id"], request["owner"]) == ("same-task", "agy:delegated")
    duplicate = run_view(*_AGY_START, input=_AGY_INTENT)
    changed = run_view(*_AGY_START, input=_AGY_INTENT.replace("private brief", "new brief"))
    assert duplicate.returncode == changed.returncode == 2
    for result, reason in [(duplicate, "agy_start_already_reserved"), (changed, "agy_start_intent_mismatch")]:
        assert json.loads(result.stdout) == {"error": reason}
        assert "private brief" not in result.stdout + result.stderr and first_id not in result.stdout + result.stderr
    reservation, = tmp_path.glob(".local/state/hw-run/wrap/agy-start-*.intent")
    assert reservation.stat().st_mode & 0o777 == 0o600
    assert len(reservation.read_text()) == 64 and "private brief" not in reservation.read_text()
    assert len(_task_calls(tmp_path)) == 1

    # Generic calls do not participate, even with the same AGY environment.
    plain = run_view("start", "--stdin", input=_AGY_INTENT)
    assert plain.returncode == 0 and json.loads(plain.stdout)["job_id"] != first_id
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", _AGY_OTHER_CHILD)
    retry = run_view(*_AGY_START, input=_AGY_INTENT)
    assert retry.returncode == 0 and json.loads(retry.stdout)["job_id"] != first_id
    assert len(_task_calls(tmp_path)) == 3


def test_agy_start_cannot_amend_an_initial_validation_refusal(agy_child, tmp_path):
    malformed = _AGY_INTENT.replace("task ", "task --not-a-valid-flag ", 1)
    refused = run_view(*_AGY_START, input=malformed)
    assert refused.returncode == 2 and "job_id" not in json.loads(refused.stdout)
    amended = run_view(*_AGY_START, input=_AGY_INTENT)
    assert amended.returncode == 2
    assert json.loads(amended.stdout) == {"error": "agy_start_intent_mismatch"}
    assert not _task_calls(tmp_path)


def test_agy_start_concurrent_calls_dispatch_once(agy_child, tmp_path, monkeypatch):
    monkeypatch.setenv("HW_FAKE_SLEEP", "0.6")  # The winner has no receipt while the other reaches the guard.
    barrier = Barrier(2, timeout=5)

    def start():
        barrier.wait()
        return run_view(*_AGY_START, input=_AGY_INTENT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(start) for _ in range(2)]
        winner, duplicate = sorted((call.result(timeout=12) for call in calls), key=lambda result: result.returncode)
    assert winner.returncode == 0 and "job_id" in json.loads(winner.stdout)
    assert duplicate.returncode == 2 and json.loads(duplicate.stdout) == {"error": "agy_start_already_reserved"}
    assert len(_task_calls(tmp_path)) == 1


def test_agy_start_wrapper_crashes_after_dispatch_before_receipt(agy_child, tmp_path, monkeypatch, capsys):
    import io

    view = load_view_module()
    monkeypatch.setattr(sys, "stdin", io.StringIO(_AGY_INTENT))

    def crash(args, process, known, wrap_path, scoped):
        assert process.wait(timeout=10) == 0
        raise SystemExit(99)

    monkeypatch.setattr(view, "_bind_and_finish", crash)
    with pytest.raises(SystemExit) as stopped:
        view.main(list(_AGY_START))
    assert stopped.value.code == 99 and not capsys.readouterr().out
    job, = agy_child.iterdir()
    assert (job / "result.json").is_file()
    retry = run_view(*_AGY_START, input=_AGY_INTENT)
    assert retry.returncode == 2 and json.loads(retry.stdout) == {"error": "agy_start_already_reserved"}
    assert job.name not in retry.stdout + retry.stderr and len(_task_calls(tmp_path)) == 1


@pytest.mark.parametrize("session", [None, "invalid/session"])
def test_agy_start_refuses_without_valid_native_identity(agy_child, tmp_path, monkeypatch, session):
    if session is None:
        monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    else:
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", session)
    monkeypatch.setenv("HW_RUN_OWNER", f"agy:{_AGY_CHILD}")  # Not evidence of the child identity.
    result = run_view(*_AGY_START, input=_AGY_INTENT)
    assert result.returncode == 2 and json.loads(result.stdout) == {"error": "agy_start_identity_unavailable"}
    assert not _task_calls(tmp_path)


def test_agy_start_never_replays_busy_id_or_relaunches_after_refusal(agy_child, tmp_path, monkeypatch):
    monkeypatch.setenv("HW_FAKE_MODE", "owner_busy")
    busy = run_view(*_AGY_START, input=_AGY_INTENT)
    assert busy.returncode == 2 and json.loads(busy.stdout)["job_id"] == "job-20260101T000099-0abcde"
    monkeypatch.delenv("HW_FAKE_MODE")
    retry = run_view(*_AGY_START, input=_AGY_INTENT)
    assert retry.returncode == 2 and json.loads(retry.stdout) == {"error": "agy_start_already_reserved"}
    assert len(_task_calls(tmp_path)) == 1


@pytest.mark.parametrize("unsafe", ["symlink", "fifo", "corrupt"])
def test_agy_start_fails_closed_on_unsafe_reservation(agy_child, tmp_path, unsafe):
    from hashlib import sha256

    wrap = tmp_path / ".local/state/hw-run/wrap"
    wrap.mkdir(parents=True, mode=0o700)
    path = wrap / f"agy-start-{sha256(f'agy:{_AGY_CHILD}'.encode()).hexdigest()}.intent"
    if unsafe == "symlink":
        path.symlink_to(tmp_path / "missing")
    elif unsafe == "fifo":
        os.mkfifo(path, 0o600)
    else:
        path.write_text("corrupt data")
    retry = run_view(*_AGY_START, input=_AGY_INTENT)
    assert retry.returncode == 2 and json.loads(retry.stdout) == {"error": "agy_start_state_unavailable"}
    assert not _task_calls(tmp_path)


# --- мотор и входы ---------------------------------------------------------------


@pytest.mark.parametrize("name", MOTORS)
def test_entry_point_forwards_to_the_motor(name: str) -> None:
    """Вход, загруженный по пути (так делают плагин и старые тесты), отдаёт объекты
    мотора, а под каноническим именем в sys.modules лежит файл из wrap — одна
    ViewError, одна redact() у плагина и ядра, без второй копии логики."""
    entry = _load(name, PLUGIN_SCRIPTS / f"{name}.py")
    canonical = sys.modules[name]
    assert Path(canonical.__file__).resolve() == (WRAP / f"{name}.py").resolve()
    assert entry.main.__module__ == canonical.__name__ and entry.main is canonical.main
    source = (PLUGIN_SCRIPTS / f"{name}.py").read_text(encoding="utf-8")
    defined = {node.name for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
    assert defined <= _ENTRY_OWN_FUNCTIONS, defined - _ENTRY_OWN_FUNCTIONS


@pytest.mark.parametrize("name", MOTORS)
def test_import_of_the_entry_point_gives_the_motor(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Обычный import по каталогу входов (plugins/…/scripts в sys.path) возвращает мотор."""
    monkeypatch.syspath_prepend(str(PLUGIN_SCRIPTS))
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    try:
        assert Path(module.__file__).resolve() == (WRAP / f"{name}.py").resolve()
        assert sys.modules[name] is module
    finally:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("name", MOTORS)
def test_entry_point_script_dispatches_cli(name: str) -> None:
    """Запуск файла входа — CLI мотора: без команды argparse входа отвечает кодом 2."""
    done = subprocess.run([sys.executable, str(PLUGIN_SCRIPTS / f"{name}.py")],
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "неверные аргументы" in done.stderr and not done.stdout


def test_copied_entry_point_finds_the_motor_next_to_hw_run(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Копия плагина в кэше Claude лежит вне чекаута: мотор — у hw-run из PATH
    (релиз: bin/hw-run и tools/hw-run/wrap), тот же поиск, что у roster.yaml."""
    release = tmp_path / "releases" / "hw-run-release-demo-20260101"
    (release / "bin").mkdir(parents=True)
    (release / "bin" / "hw-run").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (release / "bin" / "hw-run").chmod(0o755)
    (release / "tools" / "hw-run").mkdir(parents=True)
    (release / "tools" / "hw-run" / "wrap").symlink_to(WRAP)
    cache = tmp_path / "cache" / "hw-run" / "scripts"
    cache.mkdir(parents=True)
    for name in MOTORS:
        shutil.copy(PLUGIN_SCRIPTS / f"{name}.py", cache / f"{name}.py")
    job = "job-20260101T000001-aaaaaa"
    folder = tmp_path / "jobs" / job
    folder.mkdir(parents=True)
    (folder / "status.json").write_text(json.dumps({"state": "done", "rc": 0}), encoding="utf-8")
    (folder / "result.json").write_text(
        json.dumps({"job_id": job, "status": "ok", "rc": 0, "answer": "готово"}), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    nowhere = subprocess.run([sys.executable, str(cache / "hw_run_classify.py"), "classify", job],
                             capture_output=True, text=True, timeout=60, check=False,
                             env={k: v for k, v in os.environ.items()
                                  if k not in ("PATH", "CLAUDE_PLUGIN_ROOT")})
    assert nowhere.returncode != 0 and "wrap" in nowhere.stderr and not nowhere.stdout

    monkeypatch.setenv("PATH", f"{release / 'bin'}{os.pathsep}{os.environ['PATH']}")
    done = subprocess.run([sys.executable, str(cache / "hw_run_classify.py"), "classify", job],
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["category"] == "ok"


# --- владелец по оболочке (ADR 0005) ---------------------------------------------

# (переменная, значение, владелец, claude_session_id в записи: только у Claude)
SHELL_CASES = (
    ("CLAUDE_CODE_SESSION_ID", "sess-1", "claude:sess-1", "sess-1"),
    ("ANTIGRAVITY_CONVERSATION_ID", "conv-1", "agy:conv-1", None),
    ("CODEX_THREAD_ID", "thread-1", "codex:thread-1", None),
    ("CODEX_SESSION_ID", "session-1", "codex:session-1", None),
    ("ORCA_AGENT_SESSION_ID", "orca-1", "orca:orca-1", None),
)


def _start(fake_hw: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict, dict]:
    """start через вход плагина: (job_id, request.json ядра, мета запуска)."""
    monkeypatch.setenv("HW_FAKE_SLEEP", "0.2")
    done = run_view("start", "--", "task", "--agent", "fake-agent")
    assert done.returncode == 0, done.stdout + done.stderr
    job_id = json.loads(done.stdout)["job_id"]
    request = json.loads((fake_hw / job_id / "request.json").read_text(encoding="utf-8"))
    meta_path = (Path(os.environ["HOME"]) / ".local" / "state" / "hw-run" / "wrap"
                 / f"{job_id}.meta.json")
    return job_id, request, json.loads(meta_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("variable", "session", "owner", "legacy"), SHELL_CASES)
def test_start_owner_follows_the_shell(fake_hw: Path, monkeypatch: pytest.MonkeyPatch,
                                       variable: str, session: str, owner: str,
                                       legacy: str | None) -> None:
    """Владелец задания — <оболочка>:<id сессии>; ядро получает --owner, мета несёт
    owner/session_id, а claude_session_id заполняется только у Claude."""
    _no_shell_session(monkeypatch)
    monkeypatch.setenv(variable, session)
    job_id, request, meta = _start(fake_hw, monkeypatch)
    assert request["owner"] == owner
    assert meta == {"owner": owner, "session_id": session, "claude_session_id": legacy,
                    "label": None}
    status = json.loads(run_view("status", job_id).stdout)
    assert (status["owner"], status["mine"], status["claude_session_id"]) == (owner, True, legacy)


def test_owner_priority_outer_shell_before_the_cli_it_started(monkeypatch: pytest.MonkeyPatch) -> None:
    """Внешний оркестратор раньше запущенного им CLI (тот наследует его переменную):
    Claude → AGY → Codex (поток, затем сессия) → Orca; HW_RUN_OWNER — прежде всех."""
    _no_shell_session(monkeypatch)
    view = load_view_module()
    ids = {"CLAUDE_CODE_SESSION_ID": "c1", "ANTIGRAVITY_CONVERSATION_ID": "a1",
           "CODEX_THREAD_ID": "t1", "CODEX_SESSION_ID": "s1", "ORCA_AGENT_SESSION_ID": "o1"}
    for name, value in ids.items():
        monkeypatch.setenv(name, value)
    for gone, expected in ((None, "claude:c1"), ("CLAUDE_CODE_SESSION_ID", "agy:a1"),
                           ("ANTIGRAVITY_CONVERSATION_ID", "codex:t1"),
                           ("CODEX_THREAD_ID", "codex:s1"), ("CODEX_SESSION_ID", "orca:o1")):
        if gone:
            monkeypatch.delenv(gone)
        assert view.auto_owner() == expected
    monkeypatch.setenv("HW_RUN_OWNER", "alice:demo")
    assert view._current_owner() == "alice:demo"


@pytest.mark.parametrize(("variable", "session"), [(v, s) for v, s, _, _ in SHELL_CASES])
def test_malformed_session_value_gives_no_owner(monkeypatch: pytest.MonkeyPatch,
                                                variable: str, session: str) -> None:
    _no_shell_session(monkeypatch)
    view = load_view_module()
    monkeypatch.setenv(variable, "bad/id!")
    assert view.auto_owner() is None and view.current_shell() is None
    assert view._current_owner() is None and view._current_session() is None


def test_first_set_variable_decides_even_when_malformed(fake_hw: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Первая непустая переменная решает: испорченная не подменяется следующей, иначе
    владелец молча менял бы оболочку. Значение в вывод и записи не попадает."""
    _no_shell_session(monkeypatch)
    view = load_view_module()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "bad/id!")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    assert view.auto_owner() is None
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "bad/id!")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    monkeypatch.setenv("HW_FAKE_SLEEP", "0.2")
    done = run_view("start", "--", "task", "--agent", "fake-agent")
    assert done.returncode == 0, done.stdout + done.stderr
    job_id = json.loads(done.stdout)["job_id"]
    assert "owner" not in json.loads((fake_hw / job_id / "request.json").read_text())
    meta = (Path(os.environ["HOME"]) / ".local" / "state" / "hw-run" / "wrap"
            / f"{job_id}.meta.json").read_text(encoding="utf-8")
    assert json.loads(meta) == {"owner": None, "session_id": None, "claude_session_id": None,
                                "label": None}
    assert "bad/id!" not in done.stdout + done.stderr + meta


def test_mine_follows_the_shell_for_list_and_status(fake_hw: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _no_shell_session(monkeypatch)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    job_id, request, meta = _start(fake_hw, monkeypatch)
    assert json.loads(run_view("status", job_id).stdout)["mine"] is True
    rows = {r["job_id"]: r for r in json.loads(run_view("list").stdout)["jobs"]}
    assert rows[job_id]["mine"] is True
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-2")
    assert json.loads(run_view("status", job_id).stdout)["mine"] is False
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-9")
    rows = {r["job_id"]: r for r in json.loads(run_view("list").stdout)["jobs"]}
    assert (rows[job_id]["owner"], rows[job_id]["mine"]) == ("agy:conv-1", False)


def test_meta_owner_is_read_from_new_and_legacy_fields(fake_hw: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Старая запись ядра без owner: mine по мете — новое поле owner или прежний
    claude_session_id; сессия другой оболочки запись своей не считает."""
    _no_shell_session(monkeypatch)
    names = ("job-20260101T000080-aaaaaa", "job-20260101T000081-bbbbbb")
    for name in names:
        make_job(fake_hw, name, {"state": "running", "runner_pid": 424280},
                 request={"agent": "fake-agent", "task_mode": "review", "workdir": f"/tmp/{name}"})
    home = Path(os.environ["HOME"])
    write_meta(home, names[0], {"owner": "agy:conv-1", "session_id": "conv-1",
                                "claude_session_id": None, "label": None})
    write_meta(home, names[1], {"claude_session_id": "old-sess", "label": None})

    def mines() -> dict[str, bool]:
        return {r["job_id"]: r["mine"] for r in json.loads(run_view("list").stdout)["jobs"]}

    assert mines() == {names[0]: False, names[1]: False}  # без сессии — ничьё
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    assert mines() == {names[0]: True, names[1]: False}
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "old-sess")
    assert mines() == {names[0]: False, names[1]: True}
