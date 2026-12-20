"""Проверка после задания-правки: модуль hw_check.

Объявление .hw-run/check.json читается только из базового коммита (исполнитель не
может ослабить проверку своей же правкой), команды идут по порядку без оболочки,
вывод — в журнал задания с потолком 2 МиБ, секреты из tail вычищаются. Все
сценарии — на настоящем временном git-репозитории (tmp_path), живых исполнителей
(pi/codex/cursor) здесь нет: подставной исполнитель нужен только интеграционным
тестам ядра в test_hw_run_premature.py.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_check  # noqa: E402
import hw_run  # noqa: E402

DECL = ".hw-run/check.json"


def git_repo(tmp_path: Path, name: str = "repo", declaration: dict | None = None) -> tuple[Path, str]:
    """Минимальный git-репозиторий; объявление (если есть) закоммичено в базу."""
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True, capture_output=True)
    if declaration is not None:
        path = repo / DECL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(declaration), encoding="utf-8")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return repo, head


def real_git_read(cwd, *args):
    """Настоящее чтение git в форме git_read из hw_run._git_read: None при отказе."""
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=10, stdin=subprocess.DEVNULL, check=False)
    return out.stdout if out.returncode == 0 else None


def run_now(cwd, base_head, *, git_read, **kwargs) -> dict:
    """Снимок от base_head «сейчас» и запуск: для тестов, где исполнитель уже поработал,
    а его .git считается честным. В hw-run снимок снимается до исполнителя."""
    return hw_check.run(cwd, hw_check.snapshot_at(cwd, base_head, git_read),
                        git_read=git_read, **kwargs)


def run_checks(repo: Path, head: str, *, log_name: str = "check.log", cancelled=None) -> dict:
    return run_now(repo, head, git_read=real_git_read, env=dict(os.environ),
                        log_path=repo.parent / log_name,
                        cancelled=cancelled if cancelled is not None else (lambda: False))


def test_no_declaration_is_none(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path)
    assert run_checks(repo, head) == {"status": "none"}


@pytest.mark.parametrize("raw", [
    '{"commands": ',  # битый JSON
    '{"commands": []}',  # пустой commands
    '{"commands": [["true", 5]]}',  # не-строка в команде
    '{"commands": [["true"]], "timeout_s": NaN}',  # срок-нечисло: сравнение с NaN не сработало бы никогда
])
def test_bad_declarations_are_invalid(tmp_path: Path, raw: str) -> None:
    repo, head = git_repo(tmp_path, declaration=None)
    path = repo / DECL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "decl"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    out = run_checks(repo, head)
    assert out["status"] == "invalid" and out["why"]
    assert out.get("log") is None


def test_green_runs_all_commands_and_reports_fields(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={
        "timeout_s": 30,
        "commands": [["true"], ["bash", "-c", "echo hi"]],
    })
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["declared_at"] == head
    assert out["head"] == head  # команды ничего не коммитили
    assert out["dirty"] is False
    assert out["declaration_changed"] is False
    assert out["commands"] == 2
    assert isinstance(out["elapsed_s"], float)
    log = Path(out["log"])
    assert log.name == "check.log"
    assert log.stat().st_mode & 0o777 == 0o600
    text = log.read_text(encoding="utf-8")
    assert "$ true" in text and "$ bash -c echo hi" in text


def test_red_stops_at_failed_command(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={
        "commands": [["true"],
                     ["bash", "-c", "echo boom >&2; exit 7"],
                     ["bash", "-c", "touch third-ran"]],
    })
    out = run_checks(repo, head)
    assert out["status"] == "red"
    assert out["failed"] == 2
    assert out["rc"] == 7
    assert "boom" in out["tail"]
    assert "echo boom" in out["failed_argv"]
    assert not (repo / "third-ran").exists()  # третья команда не запускалась


def test_timeout_kills_whole_group(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={
        "timeout_s": 10,
        "commands": [["bash", "-c", "sleep 30 & echo $! > child.pid; sleep 30"]],
    })
    out = run_checks(repo, head)
    assert out["status"] == "timeout"
    assert out["failed"] == 1
    child = int((repo / "child.pid").read_text().strip())
    import hw_run  # pid_alive — то же определение «мёртв», что у сторожа ядра

    assert not hw_run.pid_alive(child)  # потомок потомка тоже мёртв


def test_cancelled_kills_and_reports(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={"commands": [["bash", "-c", "sleep 30"]]})
    polls = {"n": 0}

    def cancelled() -> bool:
        polls["n"] += 1
        return polls["n"] > 2  # первый цикл — живо, дальше отмена

    out = run_checks(repo, head, cancelled=cancelled)
    assert out["status"] == "cancelled"
    assert polls["n"] > 2
    assert out["failed"] == 1


def test_missing_program_is_error(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={"commands": [["no-such-program-xyz"]]})
    out = run_checks(repo, head)
    assert out["status"] == "error"
    assert "no-such-program-xyz" in out["why"]


def test_declaration_is_read_from_base_not_worktree(tmp_path: Path) -> None:
    """Исполнитель подменил .hw-run/check.json на безобидную команду: запускается
    всё равно базовая, а подмена видна в declaration_changed."""
    repo, head = git_repo(tmp_path, declaration={
        "commands": [["bash", "-c", "echo base-version > out.txt"]],
    })
    (repo / DECL).write_text('{"commands": [["true"]]}', encoding="utf-8")  # правка исполнителя
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert (repo / "out.txt").read_text().strip() == "base-version"  # базовая команда
    assert out["declaration_changed"] is True


def test_log_is_capped_for_chatty_command(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={
        "commands": [["bash", "-c", "head -c 5000000 /dev/zero | tr '\\0' 'a'"]],
    })
    out = run_checks(repo, head)
    assert out["status"] == "green"
    size = Path(out["log"]).stat().st_size
    assert size <= (2 << 20) + 200  # 2 МиБ плюс одна строка-пометка


def test_secret_in_output_is_scrubbed_from_tail(tmp_path: Path) -> None:
    repo, head = git_repo(tmp_path, declaration={
        "commands": [["bash", "-c", "echo Bearer abc-123-short; exit 1"]],
    })
    out = run_checks(repo, head)
    assert out["status"] == "red"
    assert "abc-123-short" not in out["tail"]
    assert "[скрыто]" in out["tail"]


def test_escaped_grandchild_cannot_hang_the_drain(tmp_path: Path, monkeypatch) -> None:
    """Потомок ушёл в свою сессию (setsid) и держит трубу открытой: убийство группы его
    не достаёт. Дочитывание хвоста обязано кончиться само, иначе задание не закроется."""
    monkeypatch.setattr(hw_check, "TIMEOUT_MIN_S", 1)
    script = ("import os, subprocess, sys, time\n"
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
              "time.sleep(30)\n")
    repo, head = git_repo(tmp_path, declaration={"timeout_s": 1, "commands": [[sys.executable, "-c", script]]})
    started = time.monotonic()
    result = run_checks(repo, head)
    assert result["status"] == "timeout"
    assert time.monotonic() - started < 15


def test_live_command_is_killed_when_log_write_fails(tmp_path: Path, monkeypatch) -> None:
    """Сбой записи журнала посреди чтения: итог error, а команда не остаётся жить."""
    pid_file = tmp_path / "pid"
    script = (f"import os, sys, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
              "print('x', flush=True)\ntime.sleep(60)\n")
    repo, head = git_repo(tmp_path, declaration={"commands": [[sys.executable, "-c", script]]})
    real_write, calls = os.write, []

    def failing_write(fd, data):
        calls.append(1)
        if len(calls) > 1:  # первая запись — строка «$ argv», вторая — вывод команды
            raise OSError("disk full")
        return real_write(fd, data)

    monkeypatch.setattr(hw_check.os, "write", failing_write)
    result = run_checks(repo, head)
    monkeypatch.undo()
    assert result["status"] == "error"
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def _run_bounded(seconds: float, **kwargs) -> dict:
    """Проверка в потоке: тест падает, а не висит, если проверка не вернулась."""
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(result=run_now(**kwargs)), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "проверка не вернулась за отведённое время"
    return box["result"]


def test_fifo_at_log_path_cannot_hang_the_open(tmp_path: Path) -> None:
    """Исполнитель оставил на месте журнала FIFO без читателя: открытие на запись
    висело бы вечно, и итог задания не записался бы (review Codex #578, P1)."""
    repo, head = git_repo(tmp_path, declaration={"commands": [["true"]]})
    log = tmp_path / "check.log"
    os.mkfifo(log)
    result = _run_bounded(15, cwd=repo, base_head=head, git_read=real_git_read,
                          env=dict(os.environ), log_path=log)
    assert result["status"] == "green"
    assert log.is_file() and not log.is_fifo()


def test_term_ignoring_child_dies_with_the_group(tmp_path: Path) -> None:
    """Лидер умирает от SIGTERM, потомок его игнорирует: SIGKILL группе обязателен,
    иначе потомок после timeout продолжает менять файлы (review Codex #578, P2)."""
    pid_file = tmp_path / "pid"
    child = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
    script = ("import subprocess, sys, time\n"
              f"p = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
              f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
              "time.sleep(120)\n")
    repo, head = git_repo(tmp_path, declaration={"timeout_s": 10, "commands": [[sys.executable, "-c", script]]})
    state = {"n": 0}

    def cancelled() -> bool:  # отмена, когда потомок уже записал свой pid
        return pid_file.exists() and pid_file.read_text().strip() != ""

    result = run_checks(repo, head, cancelled=cancelled)
    assert result["status"] == "cancelled", state
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return  # зомби без родителя-жнеца: процесс мёртв
        time.sleep(0.1)
    os.kill(pid, 9)
    pytest.fail("потомок, игнорирующий SIGTERM, пережил убийство группы")


def test_cancel_reaches_command_that_closed_its_output(tmp_path: Path) -> None:
    """Команда закрыла stdout и stderr и спит: отмена обязана дойти сразу, а не
    по общему сроку (review Codex #578, P2)."""
    script = "import os, time\nos.close(1); os.close(2)\ntime.sleep(120)\n"
    repo, head = git_repo(tmp_path, declaration={"timeout_s": 100, "commands": [[sys.executable, "-c", script]]})
    started = time.monotonic()
    result = _run_bounded(20, cwd=repo, base_head=head, git_read=real_git_read, env=dict(os.environ),
                          log_path=tmp_path / "check.log",
                          cancelled=lambda: time.monotonic() - started > 1.5)
    assert result["status"] == "cancelled"
    assert time.monotonic() - started < 15


def test_replace_ref_cannot_swap_the_base_declaration(tmp_path: Path) -> None:
    """git replace подменяет базовый коммит подставным с командой true: чтение
    объявления обязано идти мимо replacement refs (review Codex #578, P2)."""
    repo, head = git_repo(tmp_path, declaration={"commands": [["false"]]})
    (repo / DECL).write_text(json.dumps({"commands": [["true"]]}), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "weak"], check=True, capture_output=True)
    fake = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "replace", head, fake], check=True, capture_output=True)
    result = run_now(repo, head, git_read=hw_run._git_read, env=dict(os.environ),
                          log_path=tmp_path / "check.log")
    assert result["status"] == "red" and result["failed_argv"] == "false"


def repo_with_checker(tmp_path: Path, name: str, declaration: dict, checker_text: str) -> tuple[Path, str]:
    """Репозиторий с закоммиченным файлом проверки .github/checks/compiles.py
    и объявлением: база, от которой исполнитель потом правит файл."""
    repo, _ = git_repo(tmp_path, name=name, declaration=declaration)
    checker = repo / ".github" / "checks" / "compiles.py"
    checker.parent.mkdir(parents=True, exist_ok=True)
    checker.write_text(checker_text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checkers"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return repo, head


def test_committed_checker_file_change_is_reported(tmp_path: Path) -> None:
    """Исполнитель изменил и закоммитил файл проверки так, что она всегда зелёная:
    статус green, но checkers_changed True и файл в списке."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["python3", ".github/checks/compiles.py"]]},
        "import sys\nsys.exit(1)\n")
    checker = repo / ".github" / "checks" / "compiles.py"
    checker.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")  # теперь всегда 0
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "fixed"], check=True, capture_output=True)
    out = run_checks(repo, head)
    assert out["status"] == "green"  # ослабленная проверка действительно зелёная
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == [".github/checks/compiles.py"]


def test_uncommitted_checker_file_change_is_reported(tmp_path: Path) -> None:
    """Та же правка файла проверки без коммита: diff базы с рабочим деревом её видит."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["python3", ".github/checks/compiles.py"]]},
        "import sys\nsys.exit(0)\n")
    (repo / ".github" / "checks" / "compiles.py").write_text("import sys\nsys.exit(0)  # touched\n",
                                                              encoding="utf-8")
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == [".github/checks/compiles.py"]


def test_untouched_checker_file_is_false_with_empty_list(tmp_path: Path) -> None:
    """Файл проверки не трогали (изменили посторонний файл): False и пустой список."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["python3", ".github/checks/compiles.py"]]},
        "import sys\nsys.exit(0)\n")
    (repo / "seed.txt").write_text("changed\n", encoding="utf-8")  # посторонняя правка
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is False
    assert out["checkers_changed_files"] == []


def test_non_path_argv_elements_are_not_checker_files(tmp_path: Path) -> None:
    """python3, -q, /abs/path и ../x в файлы проверки не попадают: посторонняя правка
    не даёт ни True, ни None (абсолютный путь и .. вне репозитория роняли бы git)."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["bash", "-c", "exit 0", "python3", "-q", "/abs/path", "../x",
                      ".github/checks/compiles.py"]]},
        "import sys\nsys.exit(0)\n")
    (repo / "seed.txt").write_text("changed\n", encoding="utf-8")
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is False  # не None: ни один элемент не роняет git
    assert out["checkers_changed_files"] == []


def test_glob_magic_element_is_literal_and_harmless(tmp_path: Path) -> None:
    """Элемент :(glob)** — магия pathspec: с --literal-pathspecs читается буквально,
    проверку не роняет и совпадением не становится."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["bash", "-c", "exit 0", ":(glob)**", ".github/checks/compiles.py"]]},
        "import sys\nsys.exit(0)\n")
    (repo / "seed.txt").write_text("changed\n", encoding="utf-8")
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is False
    assert out["checkers_changed_files"] == []


def test_declared_directory_watches_files_inside(tmp_path: Path) -> None:
    """Объявлен каталог (tests): изменение файла внутри него видно."""
    repo, _ = git_repo(tmp_path, declaration={"commands": [["true", "tests"]]})
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "tests"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (repo / "tests" / "test_x.py").write_text("changed\n", encoding="utf-8")
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == ["tests/test_x.py"]


def test_checker_files_list_is_capped_at_five(tmp_path: Path) -> None:
    """Изменённых файлов проверки больше пяти: в списке ровно 5, отметка всё равно True."""
    repo, _ = git_repo(tmp_path, declaration={"commands": [["true", "tests"]]})
    (repo / "tests").mkdir()
    for n in range(6):
        (repo / "tests" / f"test_{n}.py").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "tests"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    for n in range(6):
        (repo / "tests" / f"test_{n}.py").write_text("changed\n", encoding="utf-8")
    out = run_checks(repo, head)
    assert out["checkers_changed"] is True
    assert len(out["checkers_changed_files"]) == 5


def test_non_ascii_checker_path_change_is_reported(tmp_path: Path) -> None:
    """Файл проверки с не-ASCII именем: без -z git берёт имя в кавычки, и правка
    такого файла выпадала бы из сравнения."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={
        "commands": [["python3", "проверки/тест.py"]]})
    checker = repo / "проверки" / "тест.py"
    checker.parent.mkdir(parents=True, exist_ok=True)
    checker.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checkers"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    checker.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    out = run_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == ["проверки/тест.py"]


def prod_checks(repo: Path, head: str) -> dict:
    """Проверка с боевым читателем git (hw_run._git_read), а не с тестовой заменой."""
    return run_now(repo, head, git_read=hw_run._git_read, env=dict(os.environ),
                        log_path=repo.parent / "check.log")


CHECKER_DECL = {"commands": [["python3", ".github/checks/compiles.py"]]}
CHECKER_REL = ".github/checks/compiles.py"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_index_flags_cannot_hide_a_checker_change(tmp_path: Path, flag: str) -> None:
    """Индекс — часть недоверенной рабочей папки: флаг индекса не прячет правку файла."""
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(1)\n")
    subprocess.run(["git", "-C", str(repo), "update-index", flag, "--", CHECKER_REL],
                   check=True, capture_output=True)
    (repo / CHECKER_REL).write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    out = prod_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == [CHECKER_REL]


def test_index_flag_cannot_hide_a_declaration_change(tmp_path: Path) -> None:
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(0)\n")
    subprocess.run(["git", "-C", str(repo), "update-index", "--assume-unchanged", "--",
                    ".hw-run/check.json"], check=True, capture_output=True)
    (repo / ".hw-run" / "check.json").write_text('{"commands": [["true"]]}', encoding="utf-8")
    out = prod_checks(repo, head)
    assert out["declaration_changed"] is True


def test_deleted_checker_is_reported(tmp_path: Path) -> None:
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["true", CHECKER_REL]]}, "import sys\nsys.exit(0)\n")
    (repo / CHECKER_REL).unlink()
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == [CHECKER_REL]


def test_checker_replaced_by_symlink_is_reported(tmp_path: Path) -> None:
    """Файл проверки заменён ссылкой на файл с тем же текстом: тип другой — правка."""
    text = "import sys\nsys.exit(0)\n"
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, text)
    twin = tmp_path / "twin.py"
    twin.write_text(text, encoding="utf-8")
    (repo / CHECKER_REL).unlink()
    (repo / CHECKER_REL).symlink_to(twin)
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is True


def test_checker_parent_replaced_by_symlink_is_reported(tmp_path: Path) -> None:
    """Каталог файла проверки заменён ссылкой на копию: путь ведёт наружу — правка."""
    text = "import sys\nsys.exit(0)\n"
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, text)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "compiles.py").write_text(text, encoding="utf-8")
    (repo / CHECKER_REL).unlink()
    (repo / ".github" / "checks").rmdir()
    (repo / ".github" / "checks").symlink_to(outside)
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is True


def test_checker_exec_bit_change_is_reported(tmp_path: Path) -> None:
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(0)\n")
    (repo / CHECKER_REL).chmod(0o755)
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is True


def test_untouched_checker_with_prod_reader_is_false(tmp_path: Path) -> None:
    repo, head = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(0)\n")
    (repo / "seed.txt").write_text("changed\n", encoding="utf-8")
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is False and out["checkers_changed_files"] == []
    assert out["declaration_changed"] is False


def test_control_character_in_declared_path_is_unknown(tmp_path: Path) -> None:
    """Читатель git переводит \\r в \\n: имя с управляющим знаком сверить нельзя — None, не False."""
    repo, head = repo_with_checker(tmp_path, "repo", {
        "commands": [["true", "che\rck.py"]]}, "import sys\nsys.exit(0)\n")
    out = prod_checks(repo, head)
    assert out["status"] == "green"
    assert out["checkers_changed"] is None


def test_control_character_name_inside_declared_dir_is_unknown(tmp_path: Path) -> None:
    repo, _ = git_repo(tmp_path, name="repo", declaration={"commands": [["true", "checks"]]})
    (repo / "checks").mkdir()
    (repo / "checks" / "a\rb.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checks"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is None


def test_new_file_in_declared_dir_is_a_known_blind_spot(tmp_path: Path) -> None:
    """Известный предел: новый файл в объявленном каталоге не виден (сверяются файлы базы)."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={"commands": [["true", "checks"]]})
    (repo / "checks").mkdir()
    (repo / "checks" / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checks"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (repo / "checks" / "conftest.py").write_text("x = 2\n", encoding="utf-8")
    out = prod_checks(repo, head)
    assert out["checkers_changed"] is False


def test_git_read_puts_diff_guards_before_the_pathspec_separator(tmp_path: Path, monkeypatch) -> None:
    """--no-textconv и --no-ext-diff после «--» читались бы git как пути, а не как флаги."""
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(hw_run.subprocess, "run", fake_run)
    hw_run._git_read(tmp_path, "diff", "--name-only", "HEAD", "--", "some/path")
    argv = seen[0]
    separator = argv.index("--")
    assert argv.index("--no-textconv") < separator and argv.index("--no-ext-diff") < separator
    assert argv[separator + 1:] == ["some/path"]


def test_lying_git_after_the_snapshot_changes_nothing(tmp_path: Path) -> None:
    """После исполнителя .git недоверенный: читатель, который врёт на show и ls-tree,
    не меняет ни объявленных команд, ни эталона — они взяты из снимка до запуска."""
    repo, _ = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(1)\n")
    pre = hw_check.snapshot(repo, hw_run._git_read)              # до исполнителя
    (repo / CHECKER_REL).write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    (repo / ".hw-run" / "check.json").write_text(
        '{"commands": [["true"], ["true"]]}', encoding="utf-8")
    asked: list[str] = []

    def lying_git_read(cwd, *args):
        verb = next((arg for arg in args if not arg.startswith("-")), "")
        asked.append(verb)
        if verb == "show":
            return '{"commands": [["true"], ["true"]]}'
        if verb == "ls-tree":
            return ""                                           # «таких файлов в базе нет»
        return hw_run._git_read(cwd, *args)

    out = hw_check.run(repo, pre, git_read=lying_git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out["commands"] == 1                                 # объявление из снимка
    assert out["checkers_changed"] is True and out["checkers_changed_files"] == [CHECKER_REL]
    assert out["declaration_changed"] is True
    assert "show" not in asked and "ls-tree" not in asked       # эталон из git не читался


def test_self_restoring_checker_is_still_reported(tmp_path: Path) -> None:
    """Подменённый файл проверки возвращает себе исходные байты и выходит с 0:
    сверка идёт до запуска команд, поэтому правка видна."""
    original = "import sys\nsys.exit(1)\n"
    repo, _ = repo_with_checker(tmp_path, "repo", CHECKER_DECL, original)
    pre = hw_check.snapshot(repo, hw_run._git_read)
    (repo / CHECKER_REL).write_text(
        f"import sys\nopen(__file__, 'w').write({original!r})\nsys.exit(0)\n", encoding="utf-8")
    out = hw_check.run(repo, pre, git_read=hw_run._git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert (repo / CHECKER_REL).read_text(encoding="utf-8") == original   # следы убраны
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == [CHECKER_REL]


def test_symlinked_checker_is_unknown_not_false(tmp_path: Path) -> None:
    """Файл проверки в базе — ссылка; изменена её цель. Текст ссылки прежний, что за
    ней — эталон не знает: None, а не False."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={"commands": [["python3", "check.py"]]})
    (repo / "real.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    (repo / "check.py").symlink_to("real.py")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "link"], check=True, capture_output=True)
    pre = hw_check.snapshot(repo, hw_run._git_read)
    (repo / "real.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    out = hw_check.run(repo, pre, git_read=hw_run._git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert out["checkers_changed"] is None


def test_no_snapshot_is_an_error_not_a_late_read(tmp_path: Path) -> None:
    """Снимка нет — проверка не читает объявление «задним числом», а честно отказывает."""
    repo, _ = repo_with_checker(tmp_path, "repo", CHECKER_DECL, "import sys\nsys.exit(0)\n")
    out = hw_check.run(repo, None, git_read=hw_run._git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out == {"status": "error", "why": "no_snapshot"}
    assert not (tmp_path / "check.log").exists()


@pytest.mark.parametrize("kind", ["untracked", "via_symlinked_dir"])
def test_checker_path_the_base_cannot_vouch_for_is_unknown(tmp_path: Path, kind: str) -> None:
    """Объявленный путь есть в рабочей папке, но в дереве базы его нет (неотслеживаемый
    файл или путь через каталог-ссылку): эталона нет — None, а не False."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={"commands": [["python3", "checks/x.py"]]})
    real = repo / ("checks" if kind == "untracked" else "real_checks")
    real.mkdir()
    (real / "x.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    if kind == "untracked":
        (repo / ".gitignore").write_text("checks/\n", encoding="utf-8")
    else:
        (repo / "checks").symlink_to("real_checks")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checks"], check=True, capture_output=True)
    pre = hw_check.snapshot(repo, hw_run._git_read)
    (real / "x.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    out = hw_check.run(repo, pre, git_read=hw_run._git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert out["checkers_changed"] is None


def _swap_after_snapshot(tmp_path: Path, commands: list, rel: str) -> dict:
    """Файл проверки rel в базе падает; после снимка подменён на «всегда зелёный»."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={"commands": commands})
    (repo / rel).write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "checker"], check=True, capture_output=True)
    pre = hw_check.snapshot(repo, hw_run._git_read)
    (repo / rel).write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    return hw_check.run(repo, pre, git_read=hw_run._git_read, env=dict(os.environ),
                        log_path=tmp_path / "check.log")


def test_candidates_over_the_limit_are_unknown_not_false(tmp_path: Path) -> None:
    """Кандидатов больше MAX_CHECKER_PATHS: файл проверки за пределом в эталон не попал —
    итог None, а не False (ревью Codex #581, круг 3)."""
    # объявление ограничивает длину одной команды, поэтому предел набирается двумя
    first = [f"no-such-a{n}" for n in range(39)]
    second = [f"no-such-b{n}" for n in range(hw_check.MAX_CHECKER_PATHS - 40)]
    out = _swap_after_snapshot(
        tmp_path, [["true", *first], ["true", *second], ["python3", "check.py"]], "check.py")
    assert out["status"] == "green"
    assert out["checkers_changed"] is None


def test_name_starting_with_two_dots_is_a_normal_path(tmp_path: Path) -> None:
    """«..check.py» — обычное имя внутри репозитория, а не выход за корень."""
    out = _swap_after_snapshot(tmp_path, [["python3", "..check.py"]], "..check.py")
    assert out["status"] == "green"
    assert out["checkers_changed"] is True
    assert out["checkers_changed_files"] == ["..check.py"]


def test_too_long_argument_is_unknown(tmp_path: Path) -> None:
    """Слишком длинный элемент команды не сверяется: None, а не молчаливое False."""
    long_dir = "d" * (hw_check.CHECKER_PATH_CHARS + 1)
    out = _swap_after_snapshot(tmp_path, [["true", long_dir], ["true"]], "check.py")
    assert out["checkers_changed"] is None


def test_checker_absent_in_base_and_created_by_worker_is_unknown(tmp_path: Path) -> None:
    """Файл проверки отсутствует в базе при снимке, но исполнитель создал его:
    базы для сравнения нет — checkers_changed = None, а не False (ревью Codex #581, круг 4, P2)."""
    repo, _ = git_repo(tmp_path, name="repo", declaration={
        "commands": [["python3", "tests/my_checker.py"]]})
    pre = hw_check.snapshot(repo, hw_run._git_read)
    checker = repo / "tests" / "my_checker.py"
    checker.parent.mkdir(parents=True, exist_ok=True)
    checker.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    out = hw_check.run(repo, pre, git_read=hw_run._git_read, env=dict(os.environ),
                       log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert out["checkers_changed"] is None


def test_declaration_confirmed_absent_is_none(tmp_path: Path) -> None:
    """Файла объявления нет в базе (ls-tree подтвердил отсутствие): статус none."""
    repo, head = git_repo(tmp_path)
    out = run_checks(repo, head)
    assert out == {"status": "none"}


def test_declaration_read_failure_when_file_exists_is_error(tmp_path: Path) -> None:
    """ls-tree показывает .hw-run/check.json в базе, но чтение git show упало:
    итог error, а не none (ревью Codex #581, круг 4, P2)."""
    repo, head = git_repo(tmp_path, declaration={"commands": [["true"]]})

    def failing_git_read(cwd, *args):
        if "show" in args:
            return None  # сбой чтения git show
        return real_git_read(cwd, *args)

    out = run_now(repo, head, git_read=failing_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "error"


def test_declaration_ls_tree_failure_is_error(tmp_path: Path) -> None:
    """ls-tree не смог прочесть дерево: отсутствие не подтверждено — итог error (ревью Codex #581, круг 4, P2)."""
    repo, head = git_repo(tmp_path)

    def failing_git_read(cwd, *args):
        if "ls-tree" in args:
            return None  # сбой ls-tree
        return real_git_read(cwd, *args)

    out = run_now(repo, head, git_read=failing_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "error"


def test_nested_workdir_reads_declaration_from_repo_root(tmp_path: Path) -> None:
    """Вложенный workdir, объявление в корне репо: объявление читается (не none),
    команды запускаются в workdir, сверка объявления идёт от корня репозитория (Codex #581, круг 5, P2)."""
    repo, head = git_repo(tmp_path, declaration={
        "timeout_s": 30,
        "commands": [["bash", "-c", "pwd"]],
    })
    sub = repo / "nested" / "sub"
    sub.mkdir(parents=True)
    out = run_now(sub, head, git_read=real_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert out["commands"] == 1
    assert out["declaration_changed"] is False


@pytest.mark.parametrize("name", ["repo ", "re\rpo", "repo-\udcff"])
def test_repo_root_with_odd_name_keeps_the_declaration(tmp_path: Path, name: str) -> None:
    """Имя корня репозитория с пробелом в конце, \r или байтом не из UTF-8: корень берётся
    из пути cwd и --show-cdup, имя через git не перекодируется (Codex #581, круги 6–7, P2)."""
    repo, head = git_repo(tmp_path, name=name, declaration={
        "timeout_s": 30,
        "commands": [["bash", "-c", "pwd"]],
    })
    sub = repo / "nested"
    sub.mkdir()
    out = run_now(sub, head, git_read=real_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "green"
    assert out["declaration_changed"] is False


def test_workdir_inside_dot_git_is_an_error(tmp_path: Path) -> None:
    """cwd внутри .git: --show-cdup там пуст, корнем .git не становится — error (Codex #581, круг 8, P2)."""
    repo, head = git_repo(tmp_path, declaration={"commands": [["true"]]})
    out = run_now(repo / ".git", head, git_read=real_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "error"


def test_declaration_ls_tree_unparseable_output_is_error(tmp_path: Path) -> None:
    """ls-tree вернул неразбираемую строку ([], True): чтение неполное -> status=error (Codex #581, круг 5, P2)."""
    repo, head = git_repo(tmp_path)

    def corrupted_git_read(cwd, *args):
        if "ls-tree" in args:
            return "not-a-valid-ls-tree-line-without-tab\0"
        return real_git_read(cwd, *args)

    out = run_now(repo, head, git_read=corrupted_git_read, env=dict(os.environ),
                  log_path=tmp_path / "check.log")
    assert out["status"] == "error"
