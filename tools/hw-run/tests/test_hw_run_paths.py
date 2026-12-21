"""Пути с пробелами, скобками и кириллицей доходят до исполнителя одним аргументом.

Регрессия к запрету символов в плагине hw-run: само ядро ограничений на символы
не имеет (argparse + Popen списком, без shell), поэтому `--workdir` и
`--prompt-file` с обычными печатными знаками обязаны работать. Исполнитель —
фейк `pi` из соседних тестов, настоящих агентов нет. Тест писался под уже
свободное от ограничений ядро и зелёный с первого запуска.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, fake, plain_env, read  # noqa: E402, F401  (plain_env — fixture)

# Фейк пишет свой cwd и argv (по NUL на аргумент) в cwd — заодно доказывает,
# что исполнитель правда работал в каталоге с непростым путём.
RECORDING_PI = (
    'pwd > argv.log\n'
    'printf \'%s\\0\' "$@" >> argv.log\n'
    + _pi_says("ok")
)


def test_workdir_and_prompt_file_with_tricky_chars_reach_executor(
    plain_env, tmp_path, capsys
):
    fake(plain_env, "pi", RECORDING_PI)
    workdir = tmp_path / "каталог с пробелом (1)"
    workdir.mkdir()
    prompt_file = tmp_path / "задание (черновик) 2.md"
    prompt_file.write_text("привет тест", encoding="utf-8")
    rc = hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review",
        "--workdir", str(workdir), "--prompt-file", str(prompt_file),
    ])
    assert rc == 0, capsys.readouterr().out
    job_dir = next((tmp_path / "jobs").glob("job-*"))
    assert read(job_dir, "result.json")["status"] == "ok"
    assert read(job_dir, "request.json")["workdir"] == str(workdir)
    # cwd исполнителя — каталог с пробелом, скобками и кириллицей…
    cwd_line, _, args_blob = (workdir / "argv.log").read_bytes().partition(b"\n")
    assert cwd_line.decode("utf-8") == str(workdir)
    # …а содержимое файла промпта пришло последним аргументом, одним куском
    # (перед промптом ядро добавляет преамбулу школы запуска — это его штатное поведение).
    argv = args_blob.split(b"\0")
    assert argv[-2].decode("utf-8").endswith("привет тест")


@pytest.mark.parametrize("name", [
    "dir with space (1)",
    "скобки [1] {2}",
    "отчёты и заметки-кириллица",
])
def test_workdir_alone_with_tricky_chars(plain_env, tmp_path, capsys, name):
    fake(plain_env, "pi", RECORDING_PI)
    workdir = tmp_path / name
    workdir.mkdir()
    rc = hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review",
        "--workdir", str(workdir), "hi",
    ])
    assert rc == 0, capsys.readouterr().out
    job_dir = next((tmp_path / "jobs").glob("job-*"))
    assert read(job_dir, "result.json")["status"] == "ok"
    assert (workdir / "argv.log").exists()  # исполнитель работал именно в нём
