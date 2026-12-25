"""Границы задания исполнителя (владелец 24.12.2026): названные файлы и ответ до 1500 знаков.

Предупреждение без пути к файлу — только в stderr, запуск не отклоняет; строка границы
ответа добавляется заданию-правке один раз (без дубля при автоповторе); review и check
не меняются — их вердикт читают программы."""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, env, fake, no_prior_art_gate, plain_env, read  # noqa: E402, F401  (autouse fixture)
from test_review_pick import review_env  # noqa: E402, F401


# --- единицы: строка границы ответа ---------------------------------------------------------------


def test_implementation_task_gets_the_answer_limit_line():
    assert hw_run.worker_task_text("TASK-TEXT", "implementation") \
        == "TASK-TEXT\n\n" + hw_run.ANSWER_LIMIT_NOTE


def test_review_task_is_unchanged():
    assert hw_run.worker_task_text("TASK-TEXT", "review") == "TASK-TEXT"


def test_trailing_newlines_do_not_duplicate_blanks():
    assert hw_run.worker_task_text("TASK\n\n", "implementation") \
        == "TASK\n\n" + hw_run.ANSWER_LIMIT_NOTE


# --- единицы: назван ли файл или папка ------------------------------------------------------------


@pytest.mark.parametrize("prompt", [
    "Сделай X.",
    "правь баг в коде, везде и сразу",
    "и/или да/нет — выбери сам",                       # кириллица с «/» — не путь
    "см. https://example.org/a и http://gitlab/x",     # только ссылки — не файлы задания
])
def test_no_path_is_detected(prompt):
    assert hw_run.task_names_no_path(prompt) is True


@pytest.mark.parametrize("prompt", [
    "Правь tools/hw-run/hw_run.py рядом с prior_art_problem",
    "Тесты: tools/hw-run/tests/test_hw_run_prior_art.py",
    "правь `hw_run.py`",                               # имя файла с расширением
    "приложение apps/web",                             # путь без точки и расширения
    "файл ~/notes.txt",
    "виндовый путь src\\foo.py",
    "./run.sh",
])
def test_a_named_path_disables_the_detection(prompt):
    assert hw_run.task_names_no_path(prompt) is False


def test_path_search_is_linear():
    started = time.process_time()
    assert hw_run.task_names_no_path("x" * 200_000) is True
    assert time.process_time() - started < 1  # прежний поиск: 2,5 с уже на 20 000 знаков


# --- CLI: предупреждение в stderr, запуск не отклоняется ------------------------------------------


def _task(monkeypatch, capsys, tmp_path, prompt, *extra):
    called = []
    monkeypatch.setattr(hw_run, "plan_task", lambda *a, **k: called.append(1) or {"stub": True})
    code = hw_run.main(["task", "--agent", "glm-pi", "--plan-only", *extra, prompt])
    return code, called, capsys.readouterr()


def test_cli_warns_to_stderr_but_runs(monkeypatch, capsys, tmp_path):
    code, called, out = _task(monkeypatch, capsys, tmp_path, "Сделай X.",
                              "--task-mode", "implementation", "--workdir", str(tmp_path))
    assert code == 0 and called  # запуск не отклонён
    assert hw_run.TASK_FILES_HELP in out.err           # предупреждение — только в stderr
    assert "предупреждение" not in out.out             # stdout и JSON не тронуты
    assert json.loads(out.out) == {"stub": True}


def test_cli_write_alias_warns_too(monkeypatch, capsys, tmp_path):
    code, called, out = _task(monkeypatch, capsys, tmp_path, "Сделай X.", "--write",
                              "--workdir", str(tmp_path))
    assert code == 0 and called and hw_run.TASK_FILES_HELP in out.err


def test_cli_with_a_named_path_stays_quiet(monkeypatch, capsys, tmp_path):
    code, called, out = _task(monkeypatch, capsys, tmp_path, "Сделай X. Файл: tools/hw-run/hw_run.py",
                              "--task-mode", "implementation", "--workdir", str(tmp_path))
    assert code == 0 and called and hw_run.TASK_FILES_HELP not in out.err


def test_cli_review_never_warns(monkeypatch, capsys, tmp_path):
    code, called, out = _task(monkeypatch, capsys, tmp_path, "Проверь дифф.", "--task-mode", "review")
    assert code == 0 and called and hw_run.TASK_FILES_HELP not in out.err


# --- план: строка едет исполнителю, квитанция хранит задание как дано -----------------------------


def _plan(capsys, *flags: str) -> dict:
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", *flags]) == 0
    return json.loads(capsys.readouterr().out)


def test_implementation_plan_carries_the_line_and_receipt_stays_raw(env, capsys, tmp_path):
    workdir = tmp_path / "wt"
    workdir.mkdir()
    plan = _plan(capsys, "--task-mode", "implementation", "--workdir", str(workdir), "TASK-TEXT")
    assert plan["argv"][-1] == plan["preamble"] + "TASK-TEXT\n\n" + hw_run.ANSWER_LIMIT_NOTE
    assert plan["journal"]["prompt"] == "TASK-TEXT"  # квитанция — задание как дано, без дописка


def test_review_plan_is_unchanged(env, capsys):
    plan = _plan(capsys, "--task-mode", "review", "Проверь дифф.")
    assert plan["argv"][-1] == plan["preamble"] + "Проверь дифф."
    assert plan["journal"]["prompt"] == "Проверь дифф."


def test_check_task_gets_no_line(review_env, capsys):
    assert hw_run.main(["task", "--agent", "sol-pi", "--plan-only", "--json", "--task-type", "check",
                        "--reviews-author", "glm-pi", "Проверь сборку."]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"][-1] == plan["preamble"] + "Проверь сборку."


def test_line_does_not_shrink_the_prompt_limit(env, capsys, tmp_path):
    """Задание, которое с преамбулой занимает ровно предел, запускается, на байт больше — нет."""
    mode = ("--task-mode", "implementation", "--workdir", str(tmp_path))
    size = hw_run.MAX_FINAL_PROMPT_BYTES - len(
        _plan(capsys, *mode, "x")["preamble"].encode("utf-8"))
    plan = _plan(capsys, *mode, "x" * size)
    assert plan["argv"][-1].endswith("x\n\n" + hw_run.ANSWER_LIMIT_NOTE)
    assert len(plan["argv"][-1].encode("utf-8")) < 128 * 1024
    with pytest.raises(AssertionError):
        _plan(capsys, *mode, "x" * (size + 1))


# --- автоповтор: строка появляется в каждой попытке ровно один раз --------------------------------


@pytest.mark.parametrize("tail", ["", " Ограничение 1500 знаков мешает.", " " + hw_run.ANSWER_LIMIT_NOTE])
def test_retry_carries_the_line_once_per_attempt(env, tmp_path, tail):
    """Прошлый ответ в повторе может цитировать границу — своя строка в конце остаётся."""
    from test_hw_run_premature import REFUSAL, git_repo, implementation

    repo = git_repo(tmp_path)
    seen = tmp_path / "prompts.txt"
    fake(env, "pi",
         f'for a in "$@"; do last="$a"; done\nprintf "%s\\n" "$last" >> {seen}; echo =END= >> {seen}\n' + _pi_says(REFUSAL + tail))
    result = implementation(env, repo)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert len(result["attempts"]) == 2
    text = seen.read_text(encoding="utf-8")
    assert "Повтор после пустого завершения" in text  # вторая попытка — дополненный промпт
    attempts = [t.rstrip() for t in text.split("=END=")][:2]
    assert all(t.endswith("\n\n" + hw_run.ANSWER_LIMIT_NOTE) for t in attempts)
    assert attempts[0].count(hw_run.ANSWER_LIMIT_NOTE) == 1
    assert attempts[1].count(hw_run.ANSWER_LIMIT_NOTE) == 1 + (hw_run.ANSWER_LIMIT_NOTE in tail)
    # квитанция хранит исходное задание без дописок повтора и границы
    assert read(Path(result["job_dir"]), "request.json")["prompt"] == "fix the bug"
