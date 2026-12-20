"""Хук своих раннеров (install/ci/runner-job-started.sh): ветки hh/*, форки и
непрочитанные события получают отказ до первого шага задания; свои ветки
(PR из своего репозитория, push main/develop, workflow_dispatch) проходят.
При отказе хук убивает своего предка Runner.Worker сигналом 9: простой exit 1
не мешает шагам с if: always() исполниться.

Переключателей у хука нет (их могла бы задать ветка), поэтому тесты проверяют
реальное дерево процессов и при этом никогда не трогают настоящее окружение:
любой запуск хука идёт ребёнком фальшивого Runner.Worker (исполняемый
shebang-скрипт: comm равен имени файла) в собственной сессии
(start_new_session=True) — при отказе хук находит и убивает фальшивого
Worker'а на первом же шаге подъёма, до настоящих предков; хук исполняется
как в продакшене — bash -e (так его зовёт ScriptHandler раннера). Цепочки
предков без Worker'а строятся в фальшивом /proc: константа proc_root в
копии хука подменяется на tmp-каталог, хук вообще не читает реальное дерево.
Урок круга 3: прежний тест строил реальную цепочку из 10 вложенных sh и
полагался на лимит обхода 8 уровней; когда хук стал подниматься до init,
на CI-раннере он доходил по реальному дереву до настоящего Runner.Worker
этой же работы и убивал его. Теперь хук сигналит только предку с
проверенным comm == Runner.Worker, слепой kill по $PPID исключён, а страж
(последний тест) оборачивает весь файл в обёртку с comm = Runner.Worker
и требует, чтобы после прогона она была жива.
"""
import json
import os
import signal
import stat
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "install/ci/runner-job-started.sh"

# Тестовый двойник Runner.Worker: comm равен имени файла (shebang-скрипт).
# Хук исполняется как в продакшене — bash -e (так его зовёт ScriptHandler
# раннера). Работник ждёт завершения хука и пишет файл-маркер; убитый
# сигналом 9, маркера не оставит. $1 — путь хука, $2 — каталог задания.
WORKER = """\
#!/bin/sh
hook="$1"
dir="$2"
cat "/proc/$$/comm" > "$dir/worker_comm.txt"
bash -e "$hook" 2> "$dir/hook_stderr.txt"
rc=$?
printf '%s' "$rc" > "$dir/hook_rc.txt"
echo started > "$dir/marker.txt"
"""


def make_env(dir_path, env, event=None):
    path = dir_path / "event.json"
    if event is not None:
        path.write_text(json.dumps(event), encoding="utf-8")
    return {"PATH": "/usr/bin:/bin", "GITHUB_EVENT_PATH": str(path), **env}


def make_worker(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    worker = d / "Runner.Worker"
    worker.write_text(WORKER, encoding="utf-8")
    worker.chmod(worker.stat().st_mode | stat.S_IEXEC)
    return worker, d


def patched_hook(tmp_path, proc_root, name="hook_patched.sh"):
    """Копия хука с подменённой константой proc_root: все обращения к /proc
    идут в tmp-дерево, реальное дерево процессов хук не читает вовсе.
    Замена не может пройти молча — число вхождений константы проверяется:
    путь /proc — одна константа КОДА хука, не переменная окружения (иначе
    ветка подставила бы свой «/proc»)."""
    text = HOOK.read_text(encoding="utf-8")
    assert text.count('proc_root="/proc"') == 1, (
        "путь /proc — ровно одна константа в коде хука, не переменная окружения"
    )
    hook = tmp_path / name
    hook.write_text(
        text.replace('proc_root="/proc"', f'proc_root="{proc_root}"'),
        encoding="utf-8",
    )
    hook.chmod(0o755)
    return hook


def pr(ref, fork=False):
    return {"pull_request": {"head": {"ref": ref, "repo": {"fork": fork}}}}


# --- Отказ: hh-ветки, форки, непрочитанное событие ---------------------------------

def wr(head_branch, fork):
    repo = {} if fork is None else {"fork": fork}
    return {"workflow_run": {"head_branch": head_branch, "head_repository": repo}}


DENY = [
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_HEAD_REF": "hh/work-1",
      "GITHUB_REF": "refs/heads/hh/work-1"}, None, "hh в GITHUB_HEAD_REF"),
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/hh/work-1"},
     None, "hh в GITHUB_REF (push)"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/hh/work-1"},
     None, "hh в GITHUB_REF (dispatch)"),
    ({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_HEAD_REF": "feat/x"},
     pr("hh/work-1"), "hh в head.ref события"),
    ({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_HEAD_REF": "feat/x"},
     pr("feat/x", fork=True), "форк"),
    ({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_HEAD_REF": "feat/x"},
     {"pull_request": {"head": {"ref": "feat/x"}}}, "fork отсутствует"),
    ({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_HEAD_REF": "feat/x"},
     None, "событие не читается"),
    # Класс (возврат Codex, круг 2): у pull_request_review и
    # pull_request_review_comment в payload тоже есть pull_request, но имя
    # события другое — проверка обязана срабатывать для любого события.
    ({"GITHUB_EVENT_NAME": "pull_request_review", "GITHUB_HEAD_REF": ""},
     pr("feat/x", fork=True), "форк в pull_request_review"),
    ({"GITHUB_EVENT_NAME": "pull_request_review_comment", "GITHUB_HEAD_REF": ""},
     pr("hh/work-1"), "hh в pull_request_review_comment"),
    # workflow_run несёт чужую ветку и чужой репозиторий под другими именами.
    ({"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_HEAD_REF": ""},
     wr("hh/work-1", False), "hh в workflow_run.head_branch"),
    ({"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_HEAD_REF": ""},
     wr("main", True), "форк в workflow_run.head_repository"),
    ({"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_HEAD_REF": ""},
     wr("main", None), "head_repository без fork в workflow_run"),
    # Payload обязателен для любого события: непрочитанный push — отказ.
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"},
     None, "push без payload"),
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"},
     ["not", "an", "object"], "push с payload-не-объектом"),
]


DENY_IDS = [case[2] for case in DENY]
DENY = [(case[0], case[1]) for case in DENY]


@pytest.mark.parametrize("env,event", DENY, ids=DENY_IDS)
def test_deny_kills_fake_worker(tmp_path, env, event):
    """Каждый отказ убивает Worker-предка сигналом 9 и не оставляет маркера."""
    worker, d = make_worker(tmp_path)
    proc = subprocess.run(
        [str(worker), str(HOOK), str(d)], env=make_env(d, env, event),
        capture_output=True, text=True, timeout=30, start_new_session=True,
    )
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    # Отдельный assert: comm shebang-скрипта равен имени файла — иначе вся
    # схема «фальшивый Worker» была бы фикцией.
    assert (d / "worker_comm.txt").read_text().strip() == "Runner.Worker"
    assert not (d / "marker.txt").exists(), "убитый Worker не пишет маркер"
    err = (d / "hook_stderr.txt").read_text()
    assert "runner-guard: отказ —" in err
    assert "цепочка предков: Runner.Worker" in err
    assert "пережил kill -KILL" not in err, "убитый Worker не помечается выжившим"


def test_allow_runs_to_completion_with_worker(tmp_path):
    """Разрешение: хук завершается 0, доживший Worker пишет маркер."""
    worker, d = make_worker(tmp_path)
    env = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}
    proc = subprocess.run(
        [str(worker), str(HOOK), str(d)],
        env=make_env(d, env, {"ref": "refs/heads/main"}),
        capture_output=True, text=True, timeout=30, start_new_session=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (d / "marker.txt").exists()
    assert (d / "hook_rc.txt").read_text() == "0"
    assert (d / "hook_stderr.txt").read_text() == ""


def test_no_worker_ancestor_reports_and_exits_1(tmp_path):
    """Без Worker-предка хук печатает «Runner.Worker не найден» и выходит 1.

    Подъём по цепочке из 13 уровней без единого Runner.Worker строится в
    ФАЛЬШИВОМ /proc (константа proc_root подменена): хук не читает реальное
    дерево процессов вообще — при любом сбое не может задеть процесс вне
    теста. Прежняя версия этого теста строила реальную цепочку из 10
    вложенных sh и полагалась на лимит обхода 8 уровней; когда хук стал
    подниматься до init, на CI-раннере он доходил по реальному дереву до
    настоящего Runner.Worker этой же работы и убивал его (круг 3).
    Уровень 1 цепочки — сам фальшивый Worker (хук запускается его
    ребёнком: $PPID = PID Worker'а), дальше 12 фальшивых уровней с PID
    выше типичного pid_max и завершение PPid: 1 (init).
    """
    root = tmp_path / "proc"
    root.mkdir()
    hook = patched_hook(tmp_path, root)
    worker, d = make_worker(tmp_path)
    # Фальшивое дерево обёртка пишет ДО запуска хука: $$ известен заранее,
    # гонки нет. Уровень 1 — обёртка (guard-top), не Worker: premise теста —
    # цепочка без Runner.Worker. При регрессии хука к реальному /proc
    # сигнал достался бы обёртке (её настоящий comm = Runner.Worker по
    # имени файла) — ребёнку pytest в своей сессии, дальше подъём не пошёл.
    worker.write_text("""#!/bin/sh
root="$1"; hook="$2"; dir="$3"
p=$$
mkdir -p "$root/$p"
printf 'guard-top\\n' > "$root/$p/comm"
i=1
while [ "$i" -le 12 ]; do
  n=$((4200000 + i))
  mkdir -p "$root/$n"
  printf 'chain-level-%s\\n' "$i" > "$root/$n/comm"
  printf 'PPid: %s\\n' "$n" > "$root/$p/status"
  p=$n
  i=$((i + 1))
done
printf 'PPid: 1\\n' > "$root/$p/status"
bash -e "$hook" 2> "$dir/hook_stderr.txt"
printf '%s' "$?" > "$dir/hook_rc.txt"
echo started > "$dir/marker.txt"
""", encoding="utf-8")
    env = make_env(d, {"GITHUB_EVENT_NAME": "push", "GITHUB_HEAD_REF": "hh/work-1"})
    proc = subprocess.run(
        [str(worker), str(root), str(hook), str(d)], env=env,
        capture_output=True, text=True, timeout=30, start_new_session=True,
    )
    assert proc.returncode == 0, (d / "hook_stderr.txt").read_text()
    assert (d / "hook_rc.txt").read_text() == "1"
    err = (d / "hook_stderr.txt").read_text()
    assert "Runner.Worker не найден" in err
    assert "цепочка предков: guard-top -> chain-level-1" in err
    assert "chain-level-12" in err, "обход достаёт дальше прежнего лимита 8 уровней"
    assert (d / "marker.txt").exists(), "никого не убито — Worker дожил и пишет маркер"


def test_proc_unavailable_fails_closed_without_kill(tmp_path):
    """Недоступный /proc — fail closed БЕЗ сигнала. Подтверждённого Worker
    нет, а прежний слепой kill по $PPID убивал бы непроверенный процесс
    (круг 3: под настоящим деревом CI-работы это был бы её Runner.Worker).
    Отказ задания остаётся безусловным: код хука 1. Недоступный /proc без
    root не воспроизвести, поэтому константа proc_root в копии хука
    подменяется на пустой каталог: разбор статуса ломается ровно как при
    недоступном /proc (единственность константы проверяет patched_hook).
    Родитель — фальшивый Runner.Worker: ПЕРЕЖИВАЕТ отказ, пишет маркер.
    """
    empty = tmp_path / "empty_proc"
    empty.mkdir()
    patched = patched_hook(tmp_path, empty, name="hook_proc_broken.sh")
    worker, d = make_worker(tmp_path)
    env = make_env(d, {"GITHUB_EVENT_NAME": "push", "GITHUB_HEAD_REF": "hh/work-1"},
                   {"ref": "refs/heads/hh/work-1"})
    proc = subprocess.run(
        [str(worker), str(patched), str(d)], env=env,
        capture_output=True, text=True, timeout=30, start_new_session=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (d / "hook_rc.txt").read_text() == "1", "задание отказано (exit 1)"
    assert (d / "marker.txt").exists(), "переживший Worker пишет маркер"
    err = (d / "hook_stderr.txt").read_text()
    assert "runner-guard: отказ —" in err
    assert "чтение /proc не удалось на уровне 1" in err
    assert "никого не убиваю" in err


# --- Разрешение: свои ветки ----------------------------------------------------------

# Payload теперь обязателен для любого события (fail closed), поэтому push и
# dispatch проходят только с читаемым payload без pull_request/workflow_run.
ALLOW = [
    ({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_HEAD_REF": "feat/x",
      "GITHUB_REF": "refs/heads/feat/x"}, pr("feat/x"), "своя ветка PR"),
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"},
     {"ref": "refs/heads/main", "after": "0" * 40}, "push main"),
    ({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/develop"},
     {"ref": "refs/heads/develop", "after": "0" * 40}, "push develop"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"},
     {"ref": "refs/heads/main", "inputs": {}}, "dispatch main"),
]


ALLOW_IDS = [case[2] for case in ALLOW]
ALLOW = [(case[0], case[1]) for case in ALLOW]


@pytest.mark.parametrize("env,event", ALLOW, ids=ALLOW_IDS)
def test_allow(tmp_path, env, event):
    """Свои ветки проходят до первого шага: код 0, доживший Worker пишет
    маркер. Хук не запускается «голым» процессом: регрессия, превратившая
    разрешение в отказ, не убьёт настоящий Runner.Worker на своём раннере."""
    worker, d = make_worker(tmp_path)
    proc = subprocess.run(
        [str(worker), str(HOOK), str(d)], env=make_env(d, env, event),
        capture_output=True, text=True, timeout=30, start_new_session=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (d / "marker.txt").exists(), "доживший Worker пишет маркер"
    assert (d / "hook_rc.txt").read_text() == "0"
    assert "runner-guard" not in (d / "hook_stderr.txt").read_text()


@pytest.mark.parametrize("missing", ["comm", "status", "none"])
def test_partial_proc_chain(tmp_path, missing):
    """Обрыв цепочки (нет comm или status на уровне 2) — подтверждённого
    Worker нет: отказ без сигнала, exit 1, процессы целы. Слепой kill по
    $PPID исключён (круг 3): раньше здесь родитель получал SIGKILL.
    Уровень 1 — файл-«Runner.Worker»: если хук регрессировал к реальному
    дереву, сигнал достался бы фальшивому Worker (ребёнку pytest в своей
    сессии), а не процессам прогона."""
    root = tmp_path / "proc"
    root.mkdir()
    hook = patched_hook(tmp_path, root)
    parent = tmp_path / "Runner.Worker"
    parent.write_text("""#!/bin/sh
root="$1"; hook="$2"; missing="$3"
mkdir -p "$root/$$" "$root/123456789"
printf 'shell\\n' > "$root/$$/comm"
printf 'PPid: 123456789\\n' > "$root/$$/status"
[ "$missing" = comm ] || printf 'ancestor\\n' > "$root/123456789/comm"
[ "$missing" = status ] || printf 'PPid: 1\\n' > "$root/123456789/status"
bash -e "$hook"
""")
    parent.chmod(0o755)
    proc = subprocess.run([str(parent), str(root), str(hook), missing],
                          env={"PATH": "/usr/bin:/bin", "GITHUB_HEAD_REF": "hh/x"},
                          capture_output=True, text=True, timeout=10,
                          start_new_session=True)
    if missing == "none":
        assert proc.returncode == 1
        assert "Runner.Worker не найден" in proc.stderr
    else:
        assert proc.returncode == 1
        assert "чтение /proc не удалось на уровне 2" in proc.stderr
        assert "никого не убиваю" in proc.stderr


# --- Страж: весь файл под настоящим «Runner.Worker» ---------------------------------

GUARD_ENV = "RUNNER_HOOK_GUARD_INNER"


@pytest.mark.skipif(os.environ.get(GUARD_ENV) == "1",
                    reason="внутренний прогон стража — без вложенного стража")
def test_guard_whole_file_survives_under_runner_worker_wrapper(tmp_path):
    """Страж (круг 3): ВЕСЬ файл исполняется под обёрткой с comm =
    Runner.Worker в собственной сессии — предком внутреннего pytest стоит
    фальшивый Worker, ровно как настоящий на CI-раннере. Обёртка обязана
    дожить до конца прогона: если какой-то тест поднимется по реальному
    дереву до неё или пошлёт сигнал по слепому $PPID, маркера «жив» не
    будет и страж упадёт. Внутренний прогон помечен GUARD_ENV, поэтому
    страж внутри себя стража не порождает."""
    d = tmp_path
    repo = HOOK.parents[2]  # install/ci/runner-job-started.sh → корень репозитория
    comm_file = d / "wrapper_comm.txt"
    out_file = d / "inner_out.txt"
    rc_file = d / "inner_rc.txt"
    alive_file = d / "alive.txt"
    wrapper = d / "Runner.Worker"
    wrapper.write_text(f"""#!/bin/sh
cat "/proc/$$/comm" > "{comm_file}"
cd "{repo}"
{GUARD_ENV}=1 TMPDIR="${{TMPDIR:-/tmp}}" python3 -B -m pytest -q -p no:cacheprovider tests/test_runner_job_started.py > "{out_file}" 2>&1
rc=$?
printf '%s' "$rc" > "{rc_file}"
echo alive > "{alive_file}"
exit "$rc"
""", encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    proc = subprocess.run(
        [str(wrapper)], capture_output=True, text=True, timeout=600,
        start_new_session=True,
    )
    inner_tail = out_file.read_text()[-3000:] if out_file.exists() else ""
    assert proc.returncode == 0, (
        f"обёртка-Worker не дожила до конца прогона: rc={proc.returncode}\n"
        f"{inner_tail}{proc.stderr[-500:]}"
    )
    assert comm_file.read_text().strip() == "Runner.Worker", (
        "обёртка действительно носит comm Runner.Worker"
    )
    assert rc_file.read_text() == "0", inner_tail
    assert alive_file.read_text().strip() == "alive", (
        "обёртка-Worker убита во время прогона"
    )
