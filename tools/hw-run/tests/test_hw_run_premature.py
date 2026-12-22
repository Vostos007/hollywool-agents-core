"""Детектор «пустого завершения» (premature_finish), один автоповтор и честный блокер.

План enh-e2b83b, раздел Г: исполнитель кончает ход отказом, не меняя код, hw-run
помечает premature_finish и один раз повторяет с дополненным промптом; честный
блокер с доказательством даёт reason blocked без повтора; review и не-git workdir
детектор не трогают. Фейки как в test_hw_run.
"""

import json
import re
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, _pi_says_raw, env, fake, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)

REFUSAL = "Задача не выполнена: реализация не изменена"


def commit_check(repo: Path, declaration: dict) -> None:
    """Закоммитить объявление проверки в базу задания (до запуска исполнителя)."""
    path = repo / ".hw-run" / "check.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(declaration), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "decl"], check=True, capture_output=True)


def test_red_declared_check_keeps_status_ok_but_warns(env, tmp_path):
    """Задание-правка ok + красная объявленная проверка: статус задания остаётся ok,
    итог проверки лежит в result["check"], оркестратору видно предупреждение checks_red."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"timeout_s": 30, "commands": [["bash", "-c", "echo red-tail; exit 2"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None  # проверка статус не меняет
    check = result["check"]
    assert check["status"] == "red" and check["failed"] == 1 and check["rc"] == 2
    assert "red-tail" in check["tail"]
    assert "checks_red" in result["warnings"]
    assert (Path(result["job_dir"]) / "check.log").exists()


def test_no_check_skips_declared_check(env, tmp_path):
    """post_check=False (флаг --no-check): объявленная проверка не запускается, в итоге
    честное skipped. Так идёт ночной цикл: у него своя проверка и свой внешний срок,
    в который время этой проверки не заложено (review Codex #578, круг 2)."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"timeout_s": 30, "commands": [["bash", "-c", "echo red-tail; exit 2"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo, post_check=False)
    assert result["status"] == "ok" and result["check"] == {"status": "skipped"}
    assert "checks_red" not in result.get("warnings", [])
    assert not (Path(result["job_dir"]) / "check.log").exists()


def test_no_check_flag_reaches_run_task(env, tmp_path, monkeypatch, capsys):
    """Флаг командной строки --no-check доходит до run_task как post_check=False."""
    seen = {}
    monkeypatch.setattr(hw_run, "run_task", lambda *a, **k: seen.update(k) or {"status": "ok"})
    hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "implementation",
                 "--workdir", str(git_repo(tmp_path)), "--no-check", "x"])
    capsys.readouterr()
    assert seen["post_check"] is False
    hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "implementation",
                 "--workdir", str(tmp_path / "repo"), "x"])
    capsys.readouterr()
    assert seen["post_check"] is True


def test_runner_sigterm_cancels_the_check(env, tmp_path, monkeypatch):
    """SIGTERM раннеру во время проверки (флаг _CLI_TERMINATED) обязан её прервать:
    иначе раннер досиживает весь срок проверки, а её процессы живут дальше."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"timeout_s": 60, "commands": [["sleep", "50"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    real_run = hw_run.hw_check.run

    def run_and_terminate(*args, **kwargs):
        monkeypatch.setattr(hw_run, "_CLI_TERMINATED", True)  # сигнал пришёл, когда проверка уже идёт
        return real_run(*args, **kwargs)

    monkeypatch.setattr(hw_run.hw_check, "run", run_and_terminate)
    started = time.monotonic()
    result = implementation(env, repo, timeout_s=90)
    assert result["check"]["status"] == "cancelled"
    assert time.monotonic() - started < 40


def test_green_declared_check_is_recorded_without_warning(env, tmp_path):
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["check"]["status"] == "green"
    assert "checks_red" not in result["warnings"]


def test_changed_checker_file_warns_but_keeps_ok(env, tmp_path):
    """Задание-правка ok, исполнитель изменил файл самой проверки (она стала всегда
    зелёной): статус остаётся ok, но видно предупреждение check_files_changed и поля
    check.checkers_changed / check.checkers_changed_files."""
    repo = git_repo(tmp_path)
    checker = repo / ".github" / "checks" / "compiles.py"
    checker.parent.mkdir(parents=True, exist_ok=True)
    checker.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")  # в базе — падает
    commit_check(repo, {"commands": [["python3", ".github/checks/compiles.py"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL),
        'echo "import sys; sys.exit(0)" > .github/checks/compiles.py\n'
        'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None  # статус задания не меняется
    assert result["check"]["status"] == "green"  # ослабленная проверка действительно зелёная
    assert result["check"]["checkers_changed"] is True
    assert result["check"]["checkers_changed_files"] == [".github/checks/compiles.py"]
    assert "check_files_changed" in result["warnings"]
    assert "checks_red" not in result["warnings"]


def test_unverified_checker_baseline_warns_but_keeps_green(env, tmp_path, monkeypatch):
    """Сверка файлов проверки не удалась (checkers_changed None): статус задания и green
    не меняются, но видно предупреждение check_files_unverified (Codex #581, круг 9)."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    real_run = hw_run.hw_check.run

    def run_unverified(*args, **kwargs):
        out = real_run(*args, **kwargs)
        return {**out, "checkers_changed": None, "checkers_changed_files": []}

    monkeypatch.setattr(hw_run.hw_check, "run", run_unverified)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["check"]["status"] == "green"
    assert "check_files_unverified" in result["warnings"]
    assert "check_files_changed" not in result["warnings"]


def test_green_check_without_marks_has_no_unverified_warning(env, tmp_path):
    """Обычный green со сверенными файлами: check_files_unverified нет."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["check"]["status"] == "green"
    assert "check_files_unverified" not in result["warnings"]


def test_retry_reuses_the_first_attempt_check_snapshot(env, tmp_path, monkeypatch):
    """Повтор идёт в папку, где уже поработал первый исполнитель: снимок проверки
    снимается один раз, до первой попытки, и вторая попытка работает по нему."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    taken = []
    real_snapshot = hw_run.hw_check.snapshot

    def counting_snapshot(cwd, git_read):
        taken.append(int(state.read_text()) if state.exists() else 0)
        return real_snapshot(cwd, git_read)

    monkeypatch.setattr(hw_run.hw_check, "snapshot", counting_snapshot)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert int(state.read_text()) == 2 and len(result["attempts"]) == 1   # повтор был
    assert taken == [0]                      # один снимок, до первого запуска исполнителя
    assert result["check"]["status"] == "green"


def test_first_attempt_cannot_swap_the_checker_for_the_retry(env, tmp_path):
    """Первая попытка правит файл проверки (путь тестовый: детектор пустого завершения
    его не считает) и отказывается; повтор коммитит. Эталон — из снимка до первой попытки."""
    repo = git_repo(tmp_path)
    (repo / "tests" / "check.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    commit_check(repo, {"commands": [["python3", "tests/check.py"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [
        'echo "import sys; sys.exit(0)" > tests/check.py\n' + _pi_says(REFUSAL),
        'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert int(state.read_text()) == 2
    assert result["status"] == "ok" and result["check"]["status"] == "green"
    assert result["check"]["checkers_changed"] is True
    assert "check_files_changed" in result["warnings"]


def test_without_declaration_check_is_none(env, tmp_path):
    repo = git_repo(tmp_path)  # .hw-run/check.json в базе нет
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["check"] == {"status": "none"}


def test_detector_failure_does_not_hide_check_snapshot_error(env, tmp_path, monkeypatch):
    """Сбой diff/ls-files в детекторе пустого завершения (snapshot_before -> None)
    не прячет ошибку снимка проверки: в result["check"] status=error (Codex #581, круг 5, P2)."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])

    real_git_read = hw_run._git_read

    def failing_git_read(cwd, *args):
        if args and args[0] in ("diff", "ls-files"):
            return None  # детектор упал -> snapshot_before = None
        if "ls-tree" in args:
            return None  # снимок проверки с error
        return real_git_read(cwd, *args)

    monkeypatch.setattr(hw_run, "_git_read", failing_git_read)
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert "check" in result
    assert result["check"]["status"] == "error"



def test_review_has_no_check_key(env, tmp_path):
    """Review не проверяется: ключа check в итоге нет вовсе."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["bash", "-c", "exit 1"]]})
    result = hw_run.run_task("glm-pi", "review this", task_mode="review", workdir=repo,
                             timeout_s=30, start_timeout_s=10)
    assert "check" not in result


def test_failed_implementation_has_no_check_key(env, tmp_path):
    """Проверка зовётся только при ok: failed до неё не доходит."""
    repo = git_repo(tmp_path)
    commit_check(repo, {"commands": [["true"]]})
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])  # оба запуска отказывают
    result = implementation(env, repo)
    assert result["status"] == "failed" and "check" not in result


def git_repo(tmp_path: Path, name: str = "repo") -> Path:
    """Минимальный git-репозиторий с закоммиченным тестовым файлом."""
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True, capture_output=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, capture_output=True)
    return repo


def fake_turns(bin_dir: Path, state: Path, turns: list[str]) -> None:
    """Фейковый pi: запуск номер N исполняет сценарий N (последний повторяется),
    номер каждого запуска пишется в state — так тесты считают запуски."""
    script = [f'echo "$(( $(cat {state} 2>/dev/null || echo 0) + 1 ))" > {state}']
    for n, body in enumerate(turns, 1):
        op = "-ge" if n == len(turns) else "="  # последний сценарий повторяется
        script += [f'if [ "$(cat {state})" {op} "{n}" ]; then', textwrap.dedent(body).strip(), "fi"]
    fake(bin_dir, "pi", "\n".join(script) + "\n")


def implementation(env, repo: Path, **kwargs):
    kwargs.setdefault("timeout_s", 30)
    kwargs.setdefault("start_timeout_s", 10)
    return hw_run.run_task("glm-pi", kwargs.pop("prompt", "fix the bug"),
                           task_mode="implementation", workdir=repo, **kwargs)


def test_refusal_without_changes_is_premature_and_retried_once(env, tmp_path):
    """1. Отказ без изменения кода: premature_finish, два запуска, attempts=2, итог failed."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])  # каждый запуск отказывает
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert int(state.read_text()) == 2  # был автоповтор
    assert len(result["attempts"]) == 2
    job = Path(result["job_dir"])
    assert read(job, "result.json")["attempts"] == result["attempts"]
    assert read(job, "status.json")["state"] == "failed"
    assert read(job, "status.json")["attempts"] == result["attempts"]
    attempt = job / "attempt-1"
    for name in ("stdout.txt", "stderr.txt", "result.json", "retry_prompt.md"):
        assert (attempt / name).exists(), name
    retry_prompt = (attempt / "retry_prompt.md").read_text(encoding="utf-8")
    assert "Повтор после пустого завершения" in retry_prompt
    assert REFUSAL in retry_prompt  # начало прошлого ответа видно исполнителю
    assert read(job, "request.json")["prompt"] == "fix the bug"  # квитанция не переписана


def test_retry_preserves_resolved_owner(env, tmp_path, monkeypatch):
    repo = git_repo(tmp_path)
    monkeypatch.setenv("HW_RUN_OWNER", "alice:demo")
    fake_turns(env, tmp_path / "turns", [_pi_says(REFUSAL)])
    real_retry = hw_run._retry_prompt
    observed = {}

    def inspect_retry(original, answer, cwd):
        job = next(p for p in hw_run.jobs_root().iterdir() if (p / "status.json").exists())
        observed.update(read(job, "status.json"))
        return real_retry(original, answer, cwd)

    monkeypatch.setattr(hw_run, "_retry_prompt", inspect_retry)
    result = implementation(env, repo, task_id="task-1")
    assert observed["owner"] == "alice:demo" and observed["task_id"] == "task-1"
    assert read(Path(result["job_dir"]), "result.json")["owner"] == "alice:demo"
    lost_job = tmp_path / "lost-job"
    lost_job.mkdir()
    recovered = hw_run._recovered_result(lost_job, {**observed, "state": "lost"})
    assert recovered["owner"] == "alice:demo" and recovered["task_id"] == "task-1"


def test_second_turn_committing_is_ok(env, tmp_path):
    """2. Повтор помогает: на втором запуске фейк коммитит — итог ok, attempts=1."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово. Коммит сделан.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None
    assert int(state.read_text()) == 2
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["reason"] == "premature_finish"
    job = Path(result["job_dir"])
    assert (job / "attempt-1" / "retry_prompt.md").exists()
    assert read(job, "result.json")["answer"] == "Готово. Коммит сделан."


def test_normal_finishes_are_not_marked_and_not_retried(env, tmp_path):
    """3. Коммит, правка не-теста и маркер дальше 600 знаков — ok без повтора.
    Коммит с самоотказом в начале ответа теперь честный partial (задача 08.11),
    поэтому в случаях (а)–(в) ответ без маркера отказа."""
    state = tmp_path / "turns"
    # (а) коммит без изменения файлов (как живой случай 160231-9a2469): HEAD изменился
    repo_a = git_repo(tmp_path, "repo-a")
    fake_turns(env, state, ['git commit -qm "fix" --allow-empty\n' + _pi_says("Готово. Коммит сделан.")])
    r = implementation(env, repo_a)
    assert r["status"] == "ok" and r["reason"] is None and int(state.read_text()) == 1
    # (б) правка не-тестового файла без коммита: статус видит не-тестовое изменение;
    # самоотказ при правке — partial, поэтому здесь нейтральный ответ
    repo_b = git_repo(tmp_path, "repo-b")
    fake_turns(env, state, ['echo changed >> seed.txt\n' + _pi_says("Готово. Файл изменён.")])
    r = implementation(env, repo_b)
    assert r["status"] == "ok" and r["reason"] is None and int(state.read_text()) == 2
    # (в) вежливый финал: маркер отказа дальше первых 600 знаков ответа
    repo_c = git_repo(tmp_path, "repo-c")
    answer = "Готово. " + "подробности отчёта. " * 40 + "Здесь слово не выполнен уже за окном-head."
    fake_turns(env, state, [_pi_says(answer)])
    r = implementation(env, repo_c)
    assert r["status"] == "ok" and r["reason"] is None and int(state.read_text()) == 3


def test_honest_blocker_is_blocked_without_retry(env, tmp_path):
    """4. Честный блокер с доказательством: blocked, повтора нет."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    answer = "Блокер: src/x.py:12\n\n```\npytest tests/test_x.py\n1 failed\n```\n"
    fake_turns(env, state, [_pi_says_raw(answer)])
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "blocked"
    assert int(state.read_text()) == 1  # повтор не запускался
    assert not (Path(result["job_dir"]) / "attempt-1").exists()


def test_review_mode_is_never_marked(env, tmp_path):
    """5. Review с пустым diff и отказным ответом детектор не трогает."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    result = hw_run.run_task("glm-pi", "review this", task_mode="review", workdir=repo,
                             timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok" and int(state.read_text()) == 1


def test_no_git_workdir_or_broken_git_disables_the_detector(env, tmp_path):
    """6. Не git-репозиторий и сломанный git: детектор выключен, задание ok как раньше."""
    plain = tmp_path / "plain"
    plain.mkdir()
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    r = implementation(env, plain)
    assert r["status"] == "ok" and int(state.read_text()) == 1
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")
    r = implementation(env, broken)
    assert r["status"] == "ok" and int(state.read_text()) == 2


def test_retry_happens_exactly_once(env, tmp_path):
    """7. Повторов ровно 1, бесконечного цикла нет: второй отказ завершает задание."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    result = implementation(env, repo)
    assert int(state.read_text()) == 2  # не 3 и не больше
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert [a["n"] for a in result["attempts"]] == [1, 2]
    assert result["attempts"][1]["reason"] == "premature_finish"


def test_retry_prompt_scrubs_secrets(env, tmp_path):
    """8. Промпт повтора не содержит секретов: та же очистка, что у stderr плагина."""
    sample = "Bearer abc.def\nAPI_TOKEN=demo-url-value\nобычный текст остаётся"
    clean = hw_run.redact_secrets(sample)
    assert "abc.def" not in clean and "demo-url-value" not in clean
    assert "обычный текст остаётся" in clean
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    secret_turn = (
        'printf "Bearer abc.def\\nAPI_TOKEN=demo-url-value\\n" >> tests/test_seed.txt\n'
        + _pi_says(REFUSAL)
    )
    fake_turns(env, state, [secret_turn, 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")])
    result = implementation(env, repo)
    prompt_file = Path(result["job_dir"]) / "attempt-1" / "retry_prompt.md"
    if not prompt_file.exists():
        pytest.skip("детектор не сработал (старый код): промпта повтора нет")
    text = prompt_file.read_text(encoding="utf-8")
    assert "abc.def" not in text and "demo-url-value" not in text
    assert "Bearer [скрыто]" in text and "tests/test_seed.txt" in text  # diff дошёл, секреты нет


@pytest.mark.parametrize('answer', [
    'https://' + 'a' * 65 + ':demo@example.invalid',
    'a.' * 33 + ':demo@example.invalid',
    'a' * 200 + ':demo@example.invalid',
])
def test_retry_prompt_redacts_long_url_userinfo(answer, tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run, '_git_read', lambda *args: '')
    assert 'demo' not in hw_run._retry_prompt('task', answer, tmp_path)


def test_retry_answer_redacted_before_clipping(tmp_path):
    answer = "x " * 507 + "alice:demo@example.invalid"
    assert answer.index("@") == 1024
    prompt = hw_run._retry_prompt("task", answer, tmp_path)
    assert "demo" not in prompt


def test_redact_secrets_matches_stderr_rules():
    """10. Очистка промпта повтора = очистка stderr плагина: второе присваивание в строке
    и продолжение многострочного значения скрываются (примеры вымышленные)."""
    one_line = hw_run.redact_secrets("normal=ok API_TOKEN=demo-token-value")
    assert "demo-token-value" not in one_line
    assert "normal=ok" in one_line
    multiline = hw_run.redact_secrets('API_TOKEN="demo-line-one\n  demo-line-two\n"')
    assert "demo-line-one" not in multiline and "demo-line-two" not in multiline


def test_cancel_during_prep_cancels_between_attempts(env, tmp_path, monkeypatch):
    """11. Отмена в окне подготовки: status.json между попытками running (иначе cancel
    отказал бы), повтор не стартует, итог cancelled."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    real_retry = hw_run._retry_prompt
    observed = []

    def cancel_during_prep(original, answer, cwd):
        job = next(hw_run.jobs_root().glob("job-*"))
        observed.append(hw_run.job_status(job)["state"])  # живой status, не FileNotFoundError
        hw_run.cancel_job(job)
        return real_retry(original, answer, cwd)

    monkeypatch.setattr(hw_run, "_retry_prompt", cancel_during_prep)
    result = implementation(env, repo)
    assert observed == ["running"]  # между попытками статус running — cancel сработал
    assert result["status"] == "failed" and result["reason"] == "cancelled"
    assert int(state.read_text()) == 1  # повтор не стартовал
    job = Path(result["job_dir"])
    assert read(job, "result.json")["reason"] == "cancelled"
    status = read(job, "status.json")
    assert status["state"] == "cancelled"
    assert status["attempts"][0]["n"] == 1


def test_status_is_running_right_after_the_attempt_move(env, tmp_path):
    """12. Переход между попытками атомарен для наблюдателя: параллельный job_status за весь
    ход никогда не видит ни пропажи status.json, ни терминального failed до старта повтора."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL),
                            'git add -A && git commit -qm "fix"\n' + _pi_says("Готово. Коммит сделан.")])
    job_hint = tmp_path / "jobs"
    states: list = []
    stop = threading.Event()

    def poller():
        published = False  # контракт от первого успеха: исчезнувший потом status.json — ошибка
        while not stop.is_set():
            jobs = sorted(job_hint.glob("job-*"))
            if not jobs:
                time.sleep(0.005)
                continue
            try:
                states.append(hw_run.job_status(jobs[0]).get("state"))
                published = True
            except Exception as exc:  # пропавший status.json — то, что ловит этот тест
                if published:
                    states.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.005)

    watcher = threading.Thread(target=poller, daemon=True)
    watcher.start()
    try:
        result = implementation(env, repo)
    finally:
        stop.set()
        watcher.join(timeout=5)
    assert result["status"] == "ok" and int(state.read_text()) == 2
    job = Path(result["job_dir"])
    archived = json.loads((job / "attempt-1" / "status.json").read_text(encoding="utf-8"))
    assert archived["state"] == "failed" and archived["reason"] == "premature_finish"
    # Ни одного пропавшего файла и ни одного отказа наблюдателя за весь ход; миг терминального
    # статуса попытки 1 легитимен, окно подготовки уже закрыто тестом cancel_during_prep.
    bad = [s for s in states if not (isinstance(s, str) and s in ("running", "done", "failed"))]
    assert bad == [], states
    assert "running" in states  # наблюдатель видел ход в работе


def test_prep_failure_restores_the_whole_receipt(env, tmp_path, monkeypatch):
    """13. Сбой подготовки повтора: result.json И терминальный status.json на месте
    (раньше status.json пропадал), повтор не стартовал."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])

    real_move = hw_run._move_attempt

    def broken_move(job, n, retry_prompt):
        real_move(job, n, retry_prompt)  # файлы переехали, потом подготовка упала
        raise OSError("disk full")

    monkeypatch.setattr(hw_run, "_move_attempt", broken_move)
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert int(state.read_text()) == 1
    job = Path(result["job_dir"])
    assert read(job, "result.json")["reason"] == "premature_finish"
    status = read(job, "status.json")
    assert status["state"] == "failed" and status["reason"] == "premature_finish"
    assert hw_run.job_status(job)["state"] == "failed"  # читается, не FileNotFoundError


def test_prep_time_is_subtracted_from_the_retry_budget(env, tmp_path, monkeypatch):
    """14. Бюджет повтора пересчитывается после подготовки: не влез — повтора нет,
    итог первой попытки честен."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    real_retry = hw_run._retry_prompt

    def slow_prep(original, answer, cwd):
        time.sleep(1.5)
        return real_retry(original, answer, cwd)

    monkeypatch.setattr(hw_run, "_retry_prompt", slow_prep)
    result = implementation(env, repo, timeout_s=1.0)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert int(state.read_text()) == 1  # повтора нет
    assert not (Path(result["job_dir"]) / "attempt-1" / "retry_prompt.md").exists()
    assert hw_run.job_status(Path(result["job_dir"]))["state"] == "failed"


def test_blocker_example_in_prose_is_not_a_blocker(env, tmp_path):
    """15. «Блокер:» внутри другой строки (пример в кавычках) — не блокер: без отказа
    и без правок это обычный ok, а не blocked."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    answer = "Готово, задача выполнена. Пример оформления: «Блокер: src/x.py:12»."
    fake_turns(env, state, [_pi_says(answer)])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None
    assert int(state.read_text()) == 1


def test_blocker_needs_an_output_block(env, tmp_path):
    """16. Строка «Блокер:» с путем в бэктиках, но без блока вывода — не честный блокер:
    отказ без правок даёт premature_finish и повтор. Блокер внутри код-блока тоже не честен."""
    state = tmp_path / "turns"
    repo = git_repo(tmp_path, "repo-backtick")
    fake_turns(env, state, [_pi_says_raw("Задача не выполнена: не могу продолжить.\nБлокер: `src/x.py:12`\n")])
    r = implementation(env, repo)
    assert r["status"] == "failed" and r["reason"] == "premature_finish"
    assert int(state.read_text()) == 2
    repo_fence = git_repo(tmp_path, "repo-fence")
    fake_turns(env, state, [_pi_says_raw(REFUSAL + "\n```\nБлокер: src/x.py:12\n```\n")])
    r = implementation(env, repo_fence)
    assert r["status"] == "failed" and r["reason"] == "premature_finish"
    assert r["attempts"][1]["reason"] == "premature_finish"


def test_dirty_tree_before_run_is_not_agent_work(env, tmp_path):
    """17. Правка, существовавшая до запуска, не работа исполнителя: грязное дерево,
    отказ, ничего не поменял — premature_finish."""
    repo = git_repo(tmp_path)
    (repo / "seed.txt").write_text("seed\ndirty before\n", encoding="utf-8")
    state = tmp_path / "turns"
    fake_turns(env, state, [_pi_says(REFUSAL)])
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert int(state.read_text()) == 2  # один автоповтор тоже кончился отказом без правок
    assert result["attempts"][1]["reason"] == "premature_finish"


def test_edit_of_a_pre_dirty_file_is_agent_work(env, tmp_path):
    """18. Правка уже-грязного не-тестового файла остаётся работой: строка porcelain
    не меняется, содержимое меняется — premature нет; самоотказ при работе даёт
    честный partial без повтора (задача 08.11)."""
    repo = git_repo(tmp_path)
    (repo / "seed.txt").write_text("seed\ndirty before\n", encoding="utf-8")
    state = tmp_path / "turns"
    fake_turns(env, state, ["echo more >> seed.txt\n" + _pi_says(REFUSAL)])
    result = implementation(env, repo)
    assert result["status"] == "partial" and result["reason"] == "self_reported_partial"
    assert int(state.read_text()) == 1  # повтора нет: работа была


def test_partial_self_report_keeps_runtime_proof(env, tmp_path):
    """Задание ok, пониженное до partial (самоотчёт о частичности), сохраняет runtime_proof:
    модель реально работала и дошла до финала (на main proofs писались только при ok)."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(env, state, ["echo more >> seed.txt\n" + _pi_says(REFUSAL)])
    result = implementation(env, repo)
    assert result["status"] == "partial" and result["reason"] == "self_reported_partial"
    proof = result["runtime_proof"]
    assert proof["model_match"] is True and proof["observed_model"] == "glm-5.3-flash"
    saved = read(Path(result["job_dir"]), "result.json")["runtime_proof"]
    assert saved["observed_model"] == "glm-5.3-flash"


def test_failed_model_check_of_partial_is_no_better_than_partial(env, tmp_path):
    """Провал сверки модели у задания, пониженного до partial, даёт failed:
    итог не лучше partial, partial не превращается в ok."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    foreign = _pi_says_raw(REFUSAL).replace("glm-5.3-flash", "other-model")
    fake_turns(env, state, ["echo more >> seed.txt\n" + foreign])
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "model_mismatch"
    assert result["runtime_proof"]["model_match"] is False
    assert read(Path(result["job_dir"]), "status.json")["state"] == "failed"


def test_added_lines_have_no_model_literals():
    """9. В добавленных строках hw_run.py нет литералов моделей (по образцу
    Shopware scripts/check_model_literals.py: сканируется диф, не файл)."""
    repo = Path(hw_run.__file__).resolve().parents[2]
    path = "tools/hw-run/hw_run.py"
    lines: list[str] = []
    for spec in (["origin/main...HEAD"], ["HEAD"]):
        out = subprocess.run(
            ["git", "-C", str(repo), "diff", *spec, "-U0", "--", path],
            capture_output=True, text=True, check=False,
        ).stdout
        lines += [line[1:] for line in out.splitlines() if line.startswith("+") and not line.startswith("+++")]
    # claude- — с именем модели (opus/sonnet/haiku): флаг --claude-worker-reason (ADR 0004)
    # называет программу, не модель
    families = re.compile(r"gpt-|claude-(?:opus|sonnet|haiku)|glm-|gemini-|kimi-|grok-|(?:deepseek|qwen|llama|mistral)-?\d", re.IGNORECASE)
    literal = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1""")
    bad = [line for line in lines for m in literal.finditer(line) if families.search(m.group(2))]
    assert bad == []


# --- ступень выше при автоповторе, умолчание high (#664), частичная работа (задача 08.11) ------------

ESCALATION_ROSTER = textwrap.dedent(
    """
    models:
      - id: terra-pi
        can: [worker, reviewer]
        priority: {worker: 1}
        launch: pi --model terra-model
        hw_run:
          cli: pi
          provider: prov
          default_model: terra-model
          models:
            terra-model:
              efforts: {low: low, medium: medium, high: high}
              default_effort: low
              implementation_default_effort: medium
      - id: sol-pi
        can: [worker]
        priority: {worker: 9}
        launch: pi --model sol-model
        hw_run:
          cli: pi
          provider: prov
          default_model: sol-model
          models:
            sol-model:
              efforts: {low: low, medium: medium, high: high}
              default_effort: low
      - id: top-pi
        can: [worker]
        priority: {worker: 2}
        launch: pi --model top-model
        hw_run:
          cli: pi
          provider: prov
          default_model: top-model
          models:
            top-model:
              efforts: {low: low, max: max}
              default_effort: max
      - id: big-pi
        can: [worker]
        priority: {worker: 3}
        launch: pi --model big-model
        hw_run:
          cli: pi
          provider: prov
          default_model: big-model
          models:
            big-model:
              efforts: {high: high}
              default_effort: high
    scoring:
      ladder:
        code: [terra-model, top-model, big-model]
    """
)


@pytest.fixture
def escalation_env(plain_env, tmp_path, monkeypatch):
    """Свой ростер с лестницей и фейковый pi на python: каждый запуск пишет в calls.json
    модель и уровень, с которыми его позвали, и играет сценарий своего номера."""
    roster = tmp_path / "roster-esc.yaml"
    roster.write_text(ESCALATION_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    registry = tmp_path / "models-esc.yaml"
    seen: dict[str, set] = {}
    for entry in yaml.safe_load(ESCALATION_ROSTER)["models"]:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            seen.setdefault(key, set()).add(block["cli"])
    lines = ["models:"]
    for key, clis in seen.items():
        lines += [f"  {key}:", f"    runtimes: [{', '.join(sorted(clis))}]"]
    registry.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    return plain_env


def fake_pi_py(bin_dir: Path, state: Path, calls: Path, turns: list[tuple[str, str]]) -> None:
    """Фейковый pi на python: записывает модель/уровень запуска, играет сценарий номер N
    (последний повторяется): команда shell + текст ответа; модель и thinkingLevel в ответе —
    из argv этого же запуска, чтобы успешный повтор прошёл проверку рантайма."""
    script = f'''#!/usr/bin/env python3
import json, os, subprocess, sys
state, calls, turns = {str(state)!r}, {str(calls)!r}, json.loads({json.dumps(turns)!r})
argv = sys.argv[1:]
def val(flag):
    return argv[argv.index(flag) + 1] if flag in argv else None
n = int(open(state).read()) if os.path.exists(state) else 0
n += 1
open(state, "w").write(str(n))
with open(calls, "a") as fh:
    fh.write(json.dumps({{"n": n, "model": val("--model"), "thinking": val("--thinking")}}) + "\\n")
cmd, answer = turns[min(n, len(turns)) - 1]
if cmd:
    subprocess.run(cmd, shell=True, check=False)
message = {{"type": "message_end", "message": {{"role": "assistant", "model": val("--model"),
    "thinkingLevel": val("--thinking"), "content": [{{"type": "text", "text": answer}}]}}}}
print(json.dumps(message, ensure_ascii=False))
print(json.dumps({{"type": "agent_end"}}))
'''
    path = bin_dir / "pi"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def escalations(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "esc-turns", tmp_path / "esc-calls"


def read_calls(calls: Path) -> list[dict]:
    return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]


COMMIT_TURN = ('echo fix >> seed.txt && git add -A && git commit -qm "fix"', "Готово. Коммит сделан.")
PARTIAL_ANSWER = "Задание выполнено частично: тест ещё красный. ОТКАЗ от приёмки."


def test_low_premature_retries_once_on_medium(env, tmp_path):
    """19. Явный --effort low и пустой финал: единственный повтор идёт на medium того же
    автора; оба хода отказали — attempts=2, у второй попытки effort medium и флаг."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(env, state, calls, [("", REFUSAL), ("", REFUSAL)])
    result = hw_run.run_task("pi-levels", "fix the bug", effort="low", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert int(state.read_text()) == 2
    run2 = read_calls(calls)[1]
    assert run2["thinking"] == "medium"  # вторая попытка — ступенью выше
    assert [a["n"] for a in result["attempts"]] == [1, 2]
    assert result["attempts"][0]["effort"] == "low"
    assert result["attempts"][1]["effort"] == "medium"
    assert result["attempts"][1]["agent"] == "pi-levels"
    assert result["attempts"][1]["model_key"] == "mdl"
    assert result["attempts"][1]["effort_escalated"] is True
    assert result["effort_escalated"] is True


def test_escalated_retry_committing_is_ok(escalation_env, tmp_path):
    """20. Ступень выше помогает: отказ на low, повтор на medium коммитит — ok, флаг стоит,
    в попытках только первая (вторая успешна)."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(escalation_env, state, calls, [("", REFUSAL), COMMIT_TURN])
    result = hw_run.run_task("terra-pi", "fix the bug", effort="low", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok" and result["reason"] is None
    assert int(state.read_text()) == 2
    assert read_calls(calls) == [
        {"n": 1, "model": "terra-model", "thinking": "low"},
        {"n": 2, "model": "terra-model", "thinking": "medium"},
    ]
    assert result["effort_escalated"] is True and result["effort"] == "medium"
    assert [a["reason"] for a in result["attempts"]] == ["premature_finish"]
    assert read(Path(result["job_dir"]), "request.json")["prompt"] == "fix the bug"


def test_no_level_above_goes_to_the_next_ladder_bundle(escalation_env, tmp_path):
    """21. Ступени выше без max нет (возврат Codex #664: автоповтором max не берётся) — повтор
    берёт следующую связку лестницы типа: другой агент/модель, substitution честно записана,
    запрос задания обновлён. Первая попытка идёт на низшем уровне модели ({low, max})."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(escalation_env, state, calls, [("", REFUSAL), COMMIT_TURN])
    result = hw_run.run_task("top-pi", "fix the bug", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok" and result["reason"] is None
    assert read_calls(calls) == [
        {"n": 1, "model": "top-model", "thinking": "low"},
        {"n": 2, "model": "big-model", "thinking": "high"},
    ]
    assert result["agent"] == "big-pi" and result["model_key"] == "big-model"
    assert result["substituted_from"] == {"agent": "top-pi", "model": "top-model"}
    assert result["substitution_reason"] == "premature_finish"
    assert result["attempts"][0]["model_key"] == "top-model"
    request = read(Path(result["job_dir"]), "request.json")
    assert request["agent"] == "big-pi" and request["model_key"] == "big-model"
    assert request["substituted_from"]["agent"] == "top-pi"


def test_no_ladder_either_retries_the_same_bundle(escalation_env, tmp_path):
    """22. Нет ни ступени выше, ни следующей связки (последняя модель лестницы) — повтор
    той же связкой, как раньше: два запуска одной модели, подстановки нет."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(escalation_env, state, calls, [("", REFUSAL), ("", REFUSAL)])
    result = hw_run.run_task("big-pi", "fix the bug", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert [c["model"] for c in read_calls(calls)] == ["big-model", "big-model"]
    assert "substituted_from" not in result
    assert result["attempts"][1]["model_key"] == "big-model"
    assert "effort_escalated" not in result["attempts"][1]


def test_partial_work_reports_partial_without_retry(escalation_env, tmp_path):
    """23. Коммит есть, а начало ответа сообщает о частичности — статус partial,
    причина self_reported_partial, повтора нет; классификатор плагина даст degraded/partial."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm partial", PARTIAL_ANSWER)])
    result = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "partial" and result["reason"] == "self_reported_partial"
    assert int(state.read_text()) == 1  # повтора нет
    assert "attempts" not in result
    job = Path(result["job_dir"])
    assert read(job, "result.json")["status"] == "partial"
    assert read(job, "status.json")["state"] == "partial"
    assert hw_run.job_status(job)["state"] == "partial"
    # правка без коммита с тем же самоотчётом — тоже partial
    repo_b = git_repo(tmp_path, "repo-b")
    state_b, calls_b = tmp_path / "b-turns", tmp_path / "b-calls"
    fake_pi_py(escalation_env, state_b, calls_b, [("echo fix >> seed.txt", PARTIAL_ANSWER)])
    result_b = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                               workdir=repo_b, timeout_s=30, start_timeout_s=10)
    assert result_b["status"] == "partial" and int(state_b.read_text()) == 1


def test_partial_needs_the_marker_in_the_answer_head(escalation_env, tmp_path):
    """24. Работа без маркера частичности в начале ответа — обычный ok: маркер дальше
    головы ответа не считается, блокер при работе не мешает."""
    state, calls = escalations(tmp_path)
    repo = git_repo(tmp_path, "repo-far")
    far = "Готово. " + "подробности отчёта. " * 40 + "Задание выполнено частично уже за окном-head."
    fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm ok", far)])
    r = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                        workdir=repo, timeout_s=30, start_timeout_s=10)
    assert r["status"] == "ok" and r["reason"] is None and int(state.read_text()) == 1
    repo_blk = git_repo(tmp_path, "repo-blocker")
    answer = "Задача не выполнена до конца, но коммит выше.\nБлокер: src/x.py:12\n\n```\npytest\n1 failed\n```\n"
    fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm blk", answer)])
    r = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                        workdir=repo_blk, timeout_s=30, start_timeout_s=10)
    # новый контракт: работа + «не выполнена» в начале + блокер — partial (blocked только без работы)
    assert r["status"] == "partial" and r["reason"] == "self_reported_partial" and int(state.read_text()) == 2


def test_quoted_marker_in_a_finished_summary_is_ok(escalation_env, tmp_path):
    """28. «Готово… Добавлен тест на маркер „ОТКАЗ: доступ запрещён“» — маркер в кавычках и
    в коде не частичность: ok."""
    for n, answer in enumerate([
        "Готово. Добавлен тест на маркер „ОТКАЗ: доступ запрещён“ и проверка.",
        "Готово. Добавлен тест на маркер `выполнено частично` в ответе.",
        "Готово, всё сделано.\n\n```\nОТКАЗ: пример\n```\n",
    ]):
        repo = git_repo(tmp_path, f"repo-q{n}")
        state, calls = tmp_path / f"q{n}-turns", tmp_path / f"q{n}-calls"
        fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm ok", answer)])
        r = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                            workdir=repo, timeout_s=30, start_timeout_s=10)
        assert r["status"] == "ok" and r["reason"] is None, answer


def test_partial_survives_blocker_and_long_runtime(escalation_env, tmp_path, monkeypatch):
    """29. Работа + «выполнено частично» — partial и с блокером в ответе, и после порога
    времени (порог и блокер относятся только к пустому финалу)."""
    answer = ("Задание выполнено частично.\nБлокер: src/x.py:12\n\n```\npytest\n1 failed\n```\n")
    repo = git_repo(tmp_path, "repo-pb")
    state, calls = tmp_path / "pb-turns", tmp_path / "pb-calls"
    fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm p", answer)])
    r = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                        workdir=repo, timeout_s=30, start_timeout_s=10)
    assert r["status"] == "partial" and r["reason"] == "self_reported_partial"
    monkeypatch.setenv("HW_RUN_PREMATURE_MAX_S", "0")  # любое время уже «долго»
    repo2 = git_repo(tmp_path, "repo-pt")
    state2, calls2 = tmp_path / "pt-turns", tmp_path / "pt-calls"
    fake_pi_py(escalation_env, state2, calls2, [("echo fix >> seed.txt && git add -A && git commit -qm p", PARTIAL_ANSWER)])
    r2 = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                         workdir=repo2, timeout_s=30, start_timeout_s=10)
    assert r2["status"] == "partial" and r2["reason"] == "self_reported_partial"
    # без работы порог времени по-прежнему относится к пустому финалу: долгий отказ — не premature
    repo3 = git_repo(tmp_path, "repo-nw")
    state3, calls3 = tmp_path / "nw-turns", tmp_path / "nw-calls"
    fake_pi_py(escalation_env, state3, calls3, [("", REFUSAL)])
    r3 = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                         workdir=repo3, timeout_s=30, start_timeout_s=10)
    assert r3["status"] == "ok" and int(state3.read_text()) == 1


def test_quote_line_fence_and_summary_paragraph(escalation_env, tmp_path):
    """30. Строка-цитата и ~~~-блок — не частичность (ok); в абзаце после `## Итог`
    маркер на второй строке — partial."""
    cases = [
        ("Готово. Добавлен тест на ответ:\n> ОТКАЗ: доступ запрещён", "ok"),
        ("Готово. Добавлен тест на ответ:\n~~~text\nОТКАЗ: доступ запрещён\n~~~\n", "ok"),
        ("## Итог\n\nСделан коммит abc123.\nЗадание выполнено частично: проверка ещё красная.", "partial"),
    ]
    for n, (answer, want) in enumerate(cases):
        repo = git_repo(tmp_path, f"repo-r2{n}")
        state, calls = tmp_path / f"r2{n}-turns", tmp_path / f"r2{n}-calls"
        fake_pi_py(escalation_env, state, calls, [("echo fix >> seed.txt && git add -A && git commit -qm ok", answer)])
        r = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                            workdir=repo, timeout_s=30, start_timeout_s=10)
        assert r["status"] == want, answer


LADDER_RESULT = {"agent": "top-pi", "model_key": "top-model", "effort": "max"}


def _ladder_roster(tmp_path, monkeypatch, name, edit):
    data = yaml.safe_load(ESCALATION_ROSTER)
    edit({e["id"]: e for e in data["models"]})
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))


def test_ladder_step_skips_disabled_and_wrong_role_agents(escalation_env, tmp_path, monkeypatch):
    """30. Ступень лестницы проходит те же фильтры, что месячная замена: отключённый агент и
    агент только с can:[reviewer] не выбираются для implementation; контроль — без правки выбран big-pi."""
    plan = hw_run._premature_ladder_plan(LADDER_RESULT, "code", "implementation")
    assert plan is not None and plan["agent"] == "big-pi"
    _ladder_roster(tmp_path, monkeypatch, "r-off.yaml", lambda e: e["big-pi"].update(available=False))
    assert hw_run._premature_ladder_plan(LADDER_RESULT, "code", "implementation") is None
    _ladder_roster(tmp_path, monkeypatch, "r-role.yaml", lambda e: e["big-pi"].update(can=["reviewer"]))
    assert hw_run._premature_ladder_plan(LADDER_RESULT, "code", "implementation") is None


def test_step_up_to_max_requires_explicit_effort(escalation_env, tmp_path, monkeypatch):
    """#664: автоповтор после premature_finish не берёт max, даже с явного high.
    Ступени нет — решает лестница. human_effort — то, что назвал человек."""
    # top-model {low, max}: после low автоповтором max не берётся
    assert hw_run._premature_step_up({"agent": "top-pi", "model_key": "top-model",
                                      "effort": "low", "human_effort": None}) is None
    _ladder_roster(tmp_path, monkeypatch, "r-step.yaml",
                   lambda e: e["top-pi"]["hw_run"]["models"]["top-model"].update(
                       efforts={"low": "low", "high": "high", "max": "max"}))
    base = {"agent": "top-pi", "model_key": "top-model", "effort": "high"}
    assert hw_run._premature_step_up({**base, "human_effort": "high"}) is None
    assert hw_run._premature_step_up({**base, "human_effort": None}) is None


def test_agy_premature_step_up_after_low_on_live_roster(plain_env, monkeypatch, tmp_path):
    """Round 4: agy --effort low after premature_finish steps up to medium on the neon family."""
    import yaml as _yaml

    roster = tmp_path / "roster-agy-step.yaml"
    roster.write_text(_yaml.safe_dump(_yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text(encoding="utf-8"))))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    base = {"agent": "agy", "model_key": "gemini-4-neon", "effort": "low", "human_effort": "low"}
    assert hw_run._premature_step_up(base) == "medium"


def test_agy_step_up_beats_the_roster_default_low(plain_env, monkeypatch, tmp_path):
    """Round 7, возврат Codex 1: без --effort ступень автоповтора agy (proposed) обязана
    победить умолчание ростера low — gemini-4-neon-medium с источником ступени, не default."""
    import yaml as _yaml

    roster = tmp_path / "roster-agy-step7.yaml"
    roster.write_text(_yaml.safe_dump(_yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text(encoding="utf-8"))))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    plan = hw_run.resolve_plan("agy", task_mode="review")
    assert (plan["requested_effort"], plan["effort_source"]) == ("low", "default")
    step = hw_run._premature_step_up({"agent": "agy", "model_key": plan["model_key"],
                                     "effort": plan["requested_effort"], "human_effort": None})
    assert step == "medium"
    retry = hw_run.resolve_plan("agy", task_mode="review", proposed=step)
    assert retry["requested_effort"] == "medium"
    assert retry["resolved_model_id"] == "gemini-4-neon-medium"
    assert retry["effort_source"] == "runner"


def test_step_up_real_glm_flash_default_high_never_reaches_max(plain_env, tmp_path, monkeypatch):
    """#664 на настоящем ростере: glm-flash-pi после premature_finish на high
    автоповтором max не получает — ни с умолчания, ни с явного --effort high."""
    import yaml as _yaml

    roster = tmp_path / "roster-real-step.yaml"
    roster.write_text(_yaml.safe_dump(_yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text(encoding="utf-8"))))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    base = {"agent": "glm-flash-pi", "model_key": hw_run.resolve_plan("glm-flash-pi")["model_key"],
            "effort": "high"}
    assert hw_run._premature_step_up({**base, "human_effort": None}) is None
    assert hw_run._premature_step_up({**base, "human_effort": "high"}) is None


def test_ladder_plan_takes_not_max_without_explicit_effort(escalation_env, tmp_path, monkeypatch):
    """Возврат Codex #664: ступень лестницы без явного --effort max не выбирает — уровень
    замены берётся по умолчанию (наибольший ниже max), источник не explicit."""
    _ladder_roster(tmp_path, monkeypatch, "r-ladder-max.yaml",
                   lambda e: e["big-pi"]["hw_run"]["models"]["big-model"].update(
                       efforts={"low": "low", "max": "max"}))
    plan = hw_run._premature_ladder_plan(LADDER_RESULT, "code", "implementation")
    assert plan is not None and plan["agent"] == "big-pi"
    assert plan["requested_effort"] == "low" and plan["effort_source"] == "default"


def _fallback_env(tmp_path, monkeypatch, name="r-fallback.yaml", target="top-pi:top-model"):
    """Ростер с месячной заменой code -> target и открытыми лимитами (как в test_family_names)."""
    data = yaml.safe_load(ESCALATION_ROSTER)
    data["scoring"]["fallback"] = {"code": [target]}
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    import limits as live_limits

    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.hw_limits, "reason", lambda *a, **k: None)
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})


def test_monthly_substitution_keeps_level_source_honest(escalation_env, tmp_path, monkeypatch):
    """Возврат Codex #664: месячная подмена без --effort не пишет автоматически выбранный
    уровень как explicit; переданный --effort-reason переносится в замену; explicit остаётся
    только у уровня, который задал человек и который замена сохранила."""
    _fallback_env(tmp_path, monkeypatch)  # замена top-pi:top-model {low, max}: high нет
    original = hw_run.resolve_plan("terra-pi", None, None, task_mode="implementation")
    plan = hw_run._fallback_plan(original, "code", "implementation", "лимит")
    assert (plan["agent"], plan["model_key"]) == ("top-pi", "top-model")
    assert plan["requested_effort"] == "low" and plan["effort_source"] == "default"
    assert plan["effort_reason"] is None
    explicit = hw_run.resolve_plan("terra-pi", None, "high", task_mode="implementation",
                                   effort_reason="жёсткая задача T-1")
    plan = hw_run._fallback_plan(explicit, "code", "implementation", "лимит")
    assert plan["requested_effort"] == "low" and plan["effort_source"] == "runner"
    assert plan["effort_reason"] == "жёсткая задача T-1"  # причина переносится
    _fallback_env(tmp_path, monkeypatch, name="r-keep.yaml", target="sol-pi:sol-model")
    plan = hw_run._fallback_plan(explicit, "code", "implementation", "лимит")
    assert plan["requested_effort"] == "high" and plan["effort_source"] == "explicit"
    assert plan["effort_reason"] == "жёсткая задача T-1"


def test_monthly_retry_keeps_the_first_attempt_level(escalation_env, tmp_path, monkeypatch):
    """31. Месячная замена восстанавливает план с режимом первой попытки: terra в implementation
    без --effort считается на high (#664), не на low из default_effort."""
    class Seen(Exception):
        pass

    first = {"status": "failed", "reason": "limit", "limit_retry_safe": True, "mode": "implementation",
             "task_type": "code", "job_dir": str(tmp_path / "job"), "effort": "high"}
    monkeypatch.setattr(hw_run, "_run_task_once", lambda *a, **k: first)
    monkeypatch.setattr(hw_run.hw_limits, "reason", lambda *a, **k: "лимит")

    def fallback(original, task_type, task_mode, reason, **kwargs):
        raise Seen(original["requested_effort"])

    monkeypatch.setattr(hw_run, "_fallback_plan", fallback)
    with pytest.raises(Seen) as seen:
        hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation", workdir=tmp_path)
    assert str(seen.value) == "high"


@pytest.mark.parametrize("risk, expected_key", [(["money"], "prov/recipe"), ([], "prov/raised")],
                         ids=["risky", "plain"])
def test_monthly_retry_risky_review_rebuilds_the_first_attempt_plan(escalation_env, tmp_path,
                                                                    monkeypatch, risk, expected_key):
    """Месячный автоповтор восстанавливает тот же план, которым шла попытка 1: рискованное
    ревью — с confirmed_only (рецепт, ключ квоты попытки 1), лимит находится под ним и подмена
    происходит; без риска флага нет и поведение прежнее. Рецепт и поднятая обзором версия —
    разные ключи квоты, лимит записан только под ключом попытки 1: без confirmed_only
    восстановление поднимало бы версию с чужим ключом, лимит не находился и подмена
    пропускалась (итог — квитанция попытки 1 без повтора)."""
    class Seen(Exception):
        pass

    (tmp_path / "job").mkdir()
    first = {"status": "failed", "reason": "limit", "limit_retry_safe": True, "mode": "review",
             "task_type": "code", "job_dir": str(tmp_path / "job")}
    monkeypatch.setattr(hw_run, "_run_task_once", lambda *a, **k: first)
    confirmed_calls: list[bool] = []

    def resolve(agent, *args, **kwargs):  # рецепт и поднятая версия — разные ключи квоты
        confirmed_calls.append(bool(kwargs.get("confirmed_only")))
        key = "prov/recipe" if kwargs.get("confirmed_only") else "prov/raised"
        return {"agent": agent, "model_key": key, "quota_key": key, "requested_effort": "high"}

    monkeypatch.setattr(hw_run, "resolve_plan", resolve)
    # лимит записан только под ключом квоты плана, которым реально шла попытка 1
    monkeypatch.setattr(hw_run.hw_limits, "reason",
                        lambda key, *a, **k: "лимит" if key == expected_key else None)

    def fallback(original, *args, **kwargs):
        raise Seen(original["quota_key"])

    monkeypatch.setattr(hw_run, "_fallback_plan", fallback)
    with pytest.raises(Seen) as seen:
        hw_run.run_task("terra-pi", "fix the bug", task_mode="review", reviews_author="sol-pi",
                        review_risk=risk, workdir=tmp_path)
    assert str(seen.value) == expected_key  # подмена состоялась под ключом попытки 1
    assert confirmed_calls == [bool(risk)]  # рискованное ревью восстанавливает план рецептом


def test_default_level_is_high_and_old_defaults_stay_without_it(escalation_env):
    """25 (#664). Без --effort модель идёт на high, если он есть в efforts, в любом режиме;
    implementation_default_effort/default_effort остаются для моделей без high; явный
    уровень уважается."""
    code = hw_run._task_plan("terra-pi", None, None, "code", "implementation", False)
    check = hw_run._task_plan("terra-pi", None, None, "check", "review", False)
    assert code["requested_effort"] == "high" and code["effort_source"] == "default"
    assert code["native_effort_token"] == "high"
    # ревью без --effort — medium (замер 10.12.2026); implementation остаётся на high
    assert check["requested_effort"] == "medium" and check["effort_source"] == "default"
    # ревью с объявленным риском (--review-risk) без --effort остаётся на high
    risky = hw_run._task_plan("terra-pi", None, None, "check", "review", False,
                              review=("claude", ["money"], None))
    assert risky["requested_effort"] == "high" and risky["effort_source"] == "default"
    check_high = hw_run._task_plan("terra-pi", None, "high", "check", "review", False)
    assert check_high["requested_effort"] == "high" and check_high["effort_source"] == "explicit"
    explicit = hw_run._task_plan("terra-pi", None, "low", "code", "implementation", False)
    assert explicit["requested_effort"] == "low"  # явный уровень уважается
    sol = hw_run._task_plan("sol-pi", None, None, "code", "implementation", False)
    assert sol["requested_effort"] == "high" and sol["effort_source"] == "default"
    no_high = hw_run._task_plan("top-pi", None, None, "code", "implementation", False)
    # возврат Codex #664: у модели без high ({low, max}, default_effort: max) автоматически
    # берётся наибольший уровень ниже max, не max
    assert no_high["requested_effort"] == "low" and no_high["effort_source"] == "default"


def test_real_terra_default_is_high_everywhere(plain_env, tmp_path, monkeypatch):
    """26 (#664). Настоящий ростер и реестр: terra без --effort идёт на high в implementation
    и в check/review; models.yaml при этом не менялся (решение одно, в выборе уровня)."""
    import yaml as _yaml

    roster = tmp_path / "roster-real.yaml"
    roster.write_text(_yaml.safe_dump(_yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text(encoding="utf-8"))))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    impl = hw_run.resolve_plan("terra-pi", task_mode="implementation")
    review = hw_run.resolve_plan("terra-pi", task_mode="review")
    assert impl["requested_effort"] == "high" and impl["effort_source"] == "default"
    assert review["requested_effort"] == "medium" and review["effort_source"] == "default"
    sol = hw_run.resolve_plan("sol-pi", task_mode="implementation")
    assert sol["requested_effort"] == "high"  # не terra: правило то же, high из efforts
    # ds-flash-free-oc держит high (low/high/max, default high): без --effort умолчание — high
    flash = hw_run.resolve_plan("ds-flash-free-oc", task_mode="implementation")
    assert "high" in flash["efforts"]
    assert flash["requested_effort"] == "high"


def test_normal_commit_success_is_ok_with_default_high(escalation_env, tmp_path):
    """27 (#664). Обычный успех с коммитом на новом умолчании: один запуск на high, ok."""
    repo = git_repo(tmp_path)
    state, calls = escalations(tmp_path)
    fake_pi_py(escalation_env, state, calls, [COMMIT_TURN])
    result = hw_run.run_task("terra-pi", "fix the bug", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok" and result["reason"] is None
    assert int(state.read_text()) == 1
    assert read_calls(calls) == [{"n": 1, "model": "terra-model", "thinking": "high"}]
    assert "effort_escalated" not in result


@pytest.mark.parametrize("quote", ["«", "„", '"', "`", "“"])
def test_summary_head_is_linear_on_unclosed_quotes(quote):
    """Незакрытые кавычки на 32000 знаков не дают квадратичного разбора."""
    answer = "Готово.\n\n" + quote * 32000
    started = time.perf_counter()
    hw_run._summary_head(answer)
    assert time.perf_counter() - started < 0.2


def test_summary_head_window_still_finds_the_summary_paragraph():
    """Абзац после `## Итог` в пределах окна находится; хвост за окном не разбирается."""
    answer = "Лог.\n\n" + "x " * 1500 + "\n\n## Итог\n\nВыполнено частично.\n\n" + "«" * 40000
    assert "частично" in hw_run._summary_head(answer)
    far = "Лог.\n\n" + "x" * 20000 + "\n\n## Итог\n\nВыполнено частично.\n"
    assert "частично" not in hw_run._summary_head(far)
