"""#1117: программа на Python в heredoc — не команды оболочки; неразобранное без имени агента проходит."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "no_hidden_agents.py"


def rc(command: str) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True)
    assert done.returncode in (0, 2), done.stderr[-300:]
    return done.returncode


def heredoc(body: str, opener: str = "python3 - <<'PY'") -> str:
    return f"{opener}\n{body}\nPY"


EDIT = "from pathlib import Path\np = Path('a.twig')\ns = p.read_text()\np.write_text(s.replace(\"it's\", '{{ x|raw }}'))"

PASSED = [
    pytest.param(heredoc(EDIT), id="правка-шаблона"),
    pytest.param(heredoc("x = \"\"\"a's `b` $(c\"\"\""), id="кавычки-и-скобки"),
    pytest.param(heredoc("import math, subprocess\nr = (math.pi / 2)\nsubprocess.run(['git', 'status'])"), id="pi-число"),
    pytest.param(heredoc("s = '''\nclaude -p привет\n'''\nopen('a.md', 'w').write(s)"), id="имя-без-запуска"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(['ls', '/x/.claude/hooks', 'claude/branch'])"), id="имя-в-пути"),
    pytest.param(heredoc("import subprocess\nn = ['claude', 'x']\nsubprocess.run(['git', 'log', '--author', 'claude'])"), id="имя-не-команда"),
    pytest.param(heredoc("c.execute(\"select 'a\")\nsubprocess.run(['x', \"it's\"])"), id="sql-и-апостроф"),
    pytest.param(heredoc("import asyncio\nasyncio.run(f('claude'))"), id="asyncio-run"),
    pytest.param(heredoc("import os\nos.spawnlp(os.P_WAIT, 'echo', 'echo', 'claude')"), id="имя-аргументом"),
    pytest.param(heredoc("import subprocess\na = b = 'x'\na = b + a\nb = a\nsubprocess.run([a, b, \"it's\"])"), id="переменные-по-кругу"),
    pytest.param(heredoc("s = 'Запусти `claude -p x` вручную'\nopen('a.md', 'w').write(s)"), id="markdown-в-python"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(['orca', 'orchestration', 'run-list'])"), id="разрешённая-orca"),
    pytest.param(heredoc(EDIT, "cd /x && python3.13 - <<'PY' | head -5"), id="конвейер-в-head"),
    pytest.param(heredoc(EDIT) + "\ngit diff --stat", id="команда-после"),
    pytest.param("grep -o 'href=\"[^\"]*' a | sed 's/href=\"//;s/\"$//'", id="sed-после-grep"),
    pytest.param("echo \"$(echo \"$(echo \"$(echo \"$(echo x)\")\")\")\"", id="глубокая-вложенность"),
    *(pytest.param(s, id=n) for n, s in {
        "коммит-с-пунктом": "git commit -m \"$(cat <<'EOF'\nfix: step 1) codex's review\nEOF\n)\"",
        **{f"сообщение-{c.replace(' ', '-')}": c + " \"$(cat <<'EOF'\n1) codex\nEOF\n)\"" for c in (
            "git tag v1 -m", "gh issue create --title t --body", "gh release create v1 --notes")},
        "пустая-строка-перед-ограничителем": "git commit -m \"$(cat <<'EOF'\n1) codex\n\nCo: x\n\nEOF\n)\"",
        "pr-с-пунктами": "cd x && gh pr create --title 'a b' --body \"$(cat <<'EOF'\n1) codex\n2) \"b\nEOF\n)\" --draft",
        "сообщение-со-входа": "git add -A && git commit -q -F - <<'EOF'\nfix: a\n1) codex's \"b\nEOF\ngit push",
        "команда-в-тексте-со-входа": "git commit -F - <<'EOF'\nfix docs\n\ncodex exec hi\nEOF",
        "пробел-перед-ограничителем": "git commit -F - << 'EOF'\ncodex exec hi\nEOF",
        "дефис-в-ограничителе": "git commit -F - <<'COMMIT-MSG'\ncodex exec hi\nCOMMIT-MSG",
        "file-через-равно": "git commit --file=- <<'EOF'\ncodex exec hi\nEOF",
        "git-C": "git -C . commit -F - <<'EOF'\nfix docs\n\ncodex exec hi\nEOF",
        "ключ-после-файла": "git commit -F - --amend <<'EOF'\ncodex exec hi\nEOF",
        "код-ответа-после": "git commit -F - <<'EOF'\ncodex exec hi\nEOF\necho \"rc=$?\"",
        "F-слитно": "git commit -aF- <<'EOF'\ncodex exec hi\nEOF",
        "подчёркивание-в-ограничителе": "cd /x; git commit --amend -F - <<'COMMIT_MSG'\n1) codex\nCOMMIT_MSG",
        **{f"справка-{c}": c for c in (
            "agy --version", "claude --help 2>&1 | head -5", "timeout 20 codex login status 2>&1 | head -1",
            "/usr/bin/codex --version", "codex -h", "codex -V", "claude -v", "claude -h", "cd /x && codex --version; ls $X",
            "codex --version &&\nagy --help | grep 'a|b' | wc -l", "CODEX_HOME=/x codex login status 2>/dev/null")},
        "два-сообщения": "git add -A; git commit -m \"$(cat <<'A'\n1) codex\nA\n)\" -m \"$(cat <<\"B\"\n2) b\nB\n)\"",
    }.items()),
]

DENIED = [
    pytest.param(heredoc("import subprocess\nsubprocess.run(['claude', '-p', 'x'])"), id="subprocess"),
    pytest.param(heredoc("import os\nos.system(\"cd /x && codex exec 'it'\")"), id="os-system"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(['/usr/bin/pi', '-p'])"), id="pi-полный-путь"),
    pytest.param(heredoc("import os\nos.execvp('agy', ['agy'])"), id="execvp"),
    pytest.param(heredoc("import os\nos.spawnlp(os.P_NOWAIT, 'claude', 'claude')"), id="spawnlp"),
    pytest.param(heredoc("import os\na = ['env', 'claude']\nos.execvp('env', a)"), id="execvp-через-env"),
    pytest.param(heredoc("import os\nos.execvp('bash', ['bash', '-c', 'claude -p x'])"), id="execvp-bash-c"),
    pytest.param(heredoc("import os\nos.execlp('bash', 'bash', '-c', 'claude -p x')"), id="execlp-bash-c"),
    pytest.param(heredoc("import os\nos.spawnvp(os.P_WAIT, 'bash', ['bash', '-c', 'claude -p x'])"), id="spawnvp-bash-c"),
    pytest.param(heredoc("import os\nos.spawnlp(os.P_WAIT, 'bash', 'bash', '-c', 'claude -p x')"), id="spawnlp-bash-c"),
    pytest.param(heredoc("import os\nos.posix_spawn('/bin/bash', ['bash', '-c', 'claude -p x'], {})"), id="posix-spawn-bash-c"),
    pytest.param(heredoc("import subprocess as s\ncmd = ['claude', '-p', \"it's\"]\ns.run(cmd)"), id="через-переменную"),
    pytest.param(heredoc("import subprocess as s\nexe = 'claude'\ns.run([exe, '-p', \"it's\"])"), id="имя-в-переменной"),
    pytest.param(heredoc("import os\nexe = 'claude'\nos.system(f'{exe} -p x')"), id="имя-в-f-строке"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(" + "+".join(["x"] * 3000) + ")"), id="слишком-вложено"),
    pytest.param(heredoc("import subprocess as s\ns.run('cd /x\\nclaude -p x', shell=True)"), id="перевод-строки"),
    pytest.param(heredoc("import subprocess as s\ns.run(['\\x63laude'])"), id="кодами-в-python"),
    pytest.param(heredoc("import subprocess as s\ns.run(  # it's\n  cwd='/x', args=['claude'])"), id="args-вторым"),
    pytest.param(heredoc("import asyncio\nasyncio.run(asyncio.create_subprocess_exec('claude', '-p'))"), id="asyncio-процесс"),
    pytest.param(heredoc("import os\nd = 1\nos.system(f'cd {d} && claude -p x')"), id="f-строка"),
    pytest.param(heredoc("claude -p x"), id="не-python"),
    pytest.param(heredoc("spawn \"claude -p x\"; print `claude -p x`", "ruby <<'PY'"), id="ruby"),
    pytest.param(heredoc("claude -p x", "python3 -c 'import os,sys;os.system(sys.stdin.read())' <<'PY'"), id="запуск-в-строке-открытия"),
    pytest.param(heredoc("claude -p x", "bash <<'PY'"), id="bash"),
    pytest.param(heredoc("claude -p x", "python3 <<'PY' -c 'import os,sys;os.system(sys.stdin.read())'"), id="код-после-heredoc"),
    pytest.param(heredoc("claude -p x", "python3 job.py <<'PY'"), id="данные-для-скрипта"),
    pytest.param(heredoc("print `claude -p x`;", "perl <<'PY'"), id="perl-обратные-кавычки"),
    pytest.param(heredoc("puts %x(claude -p x)", "ruby <<'PY'"), id="ruby-x"),
    pytest.param(heredoc("$x = `claude -p x`;", "php <<'PY'"), id="php-обратные-кавычки"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(\n  ['env', 'A=1', 'claude'])"), id="через-env"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(args=['timeout', '5', 'claude'])"), id="через-timeout"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(['bash', '-c', 'claude -p x'])"), id="через-bash-c"),
    pytest.param(heredoc("import subprocess\nsubprocess.run(['orca', 'agent', 'launch'])"), id="orca-запуск"),
    pytest.param("$'\\'\\x63laude' x; (( 1 ", id="код-после-апострофа"),
    pytest.param(heredoc("claude -p x", "python3 - <<'PY' | bash"), id="вывод-в-оболочку"),
    pytest.param(heredoc(EDIT) + "\nclaude -p x", id="агент-после"),
    pytest.param("claude -p x && " + heredoc(EDIT), id="агент-до"),
    pytest.param("echo \"x", id="оборванная-кавычка"),
    pytest.param("python3 - <<'PY'\nx = 1", id="незакрытый-heredoc"),
    pytest.param("claude -p \"x", id="не-разобрано-с-именем"),
    pytest.param("cl\"au\"de -p 'x", id="не-разобрано-имя-в-кавычках"),
    pytest.param("cl\\\naude -p 'x", id="не-разобрано-перенос"),
    pytest.param("$'\\x63laude' -p 'x", id="не-разобрано-кодами"),
    pytest.param("echo \"$(echo \"$(echo \"$(echo \"$(claude -p x)\")\")\")\"", id="глубоко-агент"),
    *(pytest.param(s, id=n) for n, s in {
        "сообщение-потом-агент": "git commit -m \"$(cat <<'EOF'\n1) a\nEOF\n)\"; codex exec hi",
        "агент-до-сообщения": "codex exec hi; git commit -m \"$(cat <<'EOF'\n1) a\nEOF\n)\"",
        "агент-в-подстановке-сообщения": "git commit -m \"$(cat <<'EOF'\n1) a\nEOF\ncodex exec hi)\"",
        "живое-тело-сообщения": "git commit -m \"$(cat <<EOF\n1) $(codex exec hi)\nEOF\n)\"",
        "тело-идёт-в-bash": "bash -c \"$(cat <<'EOF'\n: 1) || codex exec hi\nEOF\n)\"",
        "сообщение-в-комментарии": "# git commit -m \"$(cat <<'EOF'\ncodex exec hi\n: 1)\nEOF\n)\"",
        "сообщение-в-чужом-heredoc": "cat <<Z\ngit commit -m \"$(cat <<'EOF'\nZ\ncodex exec hi\n: 1)\nEOF\n)\"",
        "ограничитель-со-скобкой": "git commit -m \"$(cat <<'EOF'\n1 a\nEOF)\"; codex exec hi; echo \"\nEOF\n)\"",
        **{f"не-справка-{c}": c for c in (
            "codex --version x", "claude -p --version", "claude --help hi", "claude login status", "codex login",
            "codex login status x", "claude --help\t\r", "echo hi | claude --version", "echo '-p hi' | xargs claude --version",
            "claude --version $X", "claude {--version,-p}", "codex $(echo exec) --version",
            "env -S 'claude --help' -p hi", "env --split-string='claude --version' -p hi", "bash -c 'claude --help'",
            "codex login status <(echo ok)", "codex --help <(cat prompt.txt)", "codex --help >(cat)",
            "codex --help <\\\n(cat prompt.txt)", "claude --version; codex exec hi",
            "env -S\"claude -p\" codex --help", "env -S\"claude -p\"", "env -vS'claude -p'", "codex --version &> f hi", "codex --version; $@codex exec hi", "codex --version && time -p codex exec hi",
            "codex --version && echo hi | xargs -n 1 codex exec", "claude -v; time -p /usr/bin/codex exec hi",
            *(f"claude -v; time -p {name} agent launch x" for name in ("orca", "orca-dev", "orca-ide")), "claude -v; time -p hermes chat -q hi", "shopt -s expand_aliases\nalias codex='codex exec --'\ncodex --help",
            "source /tmp/x; codex --help", ". /tmp/x\ncodex --help", "PATH=/tmp/x:/bin; codex --help", "codex --version; ${X:-codex} exec hi", "/{usr/bin,bin}/codex --version", "echo `claude --version \\#123`",
            "echo hi |\n claude --version", "codex --help | bash", "codex --help | head -9 | bash", "codex --help | head -$n | bash",
            "codex --help |& bash", "codex --version \\\n exec", "codex --version#x", "\"codex --version; codex exec hi", "claude --version && claude -p hi")},
        **{f"подменённый-git-{c.split()[0]}": c + "\ngit commit -F - <<'EOF'\ncodex exec hi\nEOF" for c in (
            "alias git=bash", "shopt -s expand_aliases; alias git='bash -s'", "PATH=/tmp/x:/bin", "source /tmp/x",
            ". /tmp/x", "hash -p /bin/bash git", "function git")},
        "редактор-читает-вход": "git commit -e -F - <<'EOF'\ncodex exec hi\nEOF",
        "агент-после-сообщения-со-входа": "git commit -F - <<'EOF'\n1) a\nEOF\ncodex exec hi",
        "живое-тело-со-входа": "git commit -F - <<EOF\n1) $(codex exec hi)\nEOF",
        "тело-со-входа-в-bash": "bash -s - <<'EOF'\n: 1)\ncodex exec hi\nEOF",
        "справка-и-слова-echo": "echo 'claude --help' -p hi | bash",
        "статус-и-слова-echo": "echo 'codex login status' --json | bash",
        "справка-в-heredoc-bash": "bash <<'EOF'\nclaude --help\nEOF",
        "статус-в-heredoc-bash-s": "bash -s <<'EOF'\ncodex login status\nEOF",
        "справка-в-heredoc-через-cat": "cat <<'EOF' | bash\nclaude --help\nEOF",
        "справка-из-printf": "printf '%s\\n' 'claude --help' '-p hi' | bash",
        **{f"подстановка-после-текста-{n}": f"git commit -F - <<'EOF'\n1) x\n`claude --help\nEOF\n{c} exec hi" for n, c in enumerate(
            ("$@codex", "time -p codex", "xargs -n 1 codex", "${X:-codex}", "{codex,-p}", "c?dex", "\"$X\""))},
        "чужой-короткий-ключ": "agy -v",
        "короткий-ключ-и-слово": "claude -v hi",
        "агент-после-дефиса": "git commit -F - <<'COMMIT-MSG'\nx\nCOMMIT-MSG\ncodex exec hi",
        "второй-heredoc-в-bash": "git commit -F - <<'EOF' | bash\n1)\ncodex exec hi\nEOF",
        "сообщение-псевдоним-git": "git config alias.x \"$(cat <<'EOF'\n!codex exec 1)\nEOF\n)\"",
    }.items()),
]


@pytest.mark.parametrize("command", PASSED)
def test_passed(command: str) -> None:
    assert rc(command) == 0


@pytest.mark.parametrize("command", DENIED)
def test_denied(command: str) -> None:
    assert rc(command) == 2


@pytest.mark.parametrize("cmd, expected", [
    (["bash", "-c", "cd /tmp && codex", "--help"], 2), (["bash", "-c", "echo ready; codex login", "status"], 2),
    (["git", "status"], 0)], ids=str)
def test_a_command_given_as_a_list_gets_no_relief(cmd, expected):
    """`bash -c 'codex' --help` запускает codex без ключей: после склейки списка этого не видно."""
    payload = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": cmd}})
    assert subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True).returncode == expected
