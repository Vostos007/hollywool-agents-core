"""Регрессии PR #435: команды, которые упрощённая версия пропускала, а main отказывал.

Хук ловит только имя файла политики, написанное открытым текстом (после снятия
кавычек и обратной косой), рядом с писателем. Это не замок: переменные, маски,
find -delete, base64, скрипт из файла проходят и на main.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "no_hidden_agents.py"
P = ".agent/artifacts/GUARD_POLICY.json"


def _hook():
    import importlib.util
    spec = importlib.util.spec_from_file_location("no_hidden_agents_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOK.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(HOOK.parent))
    return module


def rc(command: str) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True)
    assert done.returncode in (0, 2), done.stderr[-300:]
    return done.returncode


DENIED = [
    pytest.param('rm .agent/artifacts/GUARD_"POLICY".json', id="имя-разбито-кавычками"),
    pytest.param("rm .agent/artifacts/GUARD_'POLICY'.json", id="имя-разбито-одинарными"),
    pytest.param("rm .agent/artifacts/GUARD_\\POLICY.json", id="имя-разбито-обратной-косой"),
    pytest.param("cp /tmp/GUARD_POLICY.json .agent/artifacts/", id="копия-в-папку"),
    pytest.param("cp /tmp/GUARD_POLICY.json .agent/artifacts", id="копия-в-папку-без-слэша"),
    pytest.param("cp -t .agent/artifacts /tmp/GUARD_POLICY.json", id="cp-t"),
    pytest.param("cp --target-directory=.agent/artifacts /tmp/GUARD_POLICY.json", id="cp-target-directory"),
    pytest.param("rsync -a /tmp/GUARD_POLICY.json .agent/artifacts/", id="rsync-в-папку"),
    pytest.param("install -m 644 /tmp/GUARD_POLICY.json .agent/artifacts/", id="install-в-папку"),
    pytest.param("ln -sf /tmp/GUARD_POLICY.json " + P, id="ln-на-политику"),
    pytest.param("mv /tmp/GUARD_POLICY.json .agent/artifacts/", id="mv-в-папку"),
    pytest.param("/bin/rm " + P, id="rm-по-полному-пути"),
    pytest.param("/usr/bin/tee " + P, id="tee-по-полному-пути"),
    pytest.param("/usr/bin/cp /tmp/GUARD_POLICY.json .agent/artifacts/", id="cp-по-полному-пути"),
    pytest.param("/usr/bin/python3 -c \"import os;os.remove('" + P + "')\"", id="python3-по-полному-пути"),
    pytest.param("/usr/local/bin/rsync -a /tmp/GUARD_POLICY.json .agent/artifacts/", id="rsync-по-полному-пути"),
    pytest.param("echo ok; /bin/mv " + P + " /tmp/x", id="mv-после-разделителя"),
    pytest.param("php -r 'unlink(\".agent/artifacts/GUARD_POLICY.json\");'", id="php"),
    pytest.param("awk 'BEGIN{system(\"rm " + P + "\")}'", id="awk"),
    pytest.param("bash -c 'cat /dev/null > " + P + "'", id="bash-перенаправление"),
    pytest.param("sh -c 'rm " + P + "'", id="sh"),
    pytest.param("zsh -c 'rm " + P + "'", id="zsh"),
]


@pytest.mark.parametrize("command", DENIED)
def test_policy_write_forms_are_denied(command: str) -> None:
    assert rc(command) == 2


PASSED = [
    pytest.param("cat " + P, id="cat"),
    pytest.param("sha256sum .agent/artifacts/GUARD_POLICY.sha256", id="sha256sum"),
    pytest.param("cp " + P + " /tmp/x", id="копия-политики-наружу"),
    pytest.param("cp /tmp/a /tmp/b", id="посторонний-cp"),
    pytest.param("/usr/bin/cp " + P + " /tmp/x", id="cp-политики-наружу-по-полному-пути"),
    pytest.param("/bin/cat " + P, id="cat-по-полному-пути"),
    pytest.param("/bin/ls .agent/artifacts/", id="ls-каталога"),
    pytest.param("cp -t /tmp/dst /tmp/a", id="cp-t-посторонний"),
    pytest.param("rm GUARD_POLICY.json", id="rm-вне-artifacts"),
]


@pytest.mark.parametrize("command", PASSED)
def test_reads_and_unrelated_commands_pass(command: str) -> None:
    assert rc(command) == 0


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("codex exec hi", id="codex"),
        pytest.param("claude -p hi", id="claude"),
        pytest.param("pi -p hi", id="pi"),
    ],
)
def test_direct_agent_launches_are_denied(command: str) -> None:
    assert rc(command) == 2


# BL-75e5868d: слой Б не должен принимать за запись команду аудита, где имя политики лишь упомянуто.
AUDIT_PASSED = [
    pytest.param("grep -n GUARD_POLICY .agent/artifacts/notes.txt | head -5", id="grep-упоминание"),
    pytest.param("rg 'rm .agent/artifacts/GUARD_POLICY.json' docs/ | wc -l", id="rg-текст-про-rm"),
    pytest.param("echo 'sed -i x .agent/artifacts/GUARD_POLICY.json is forbidden'", id="echo-текст"),
    pytest.param("cat docs/a.md | grep -c 'tee .agent/artifacts/GUARD_POLICY.sha256'", id="cat-grep"),
    pytest.param("ls .agent/artifacts/ && sha256sum .agent/artifacts/GUARD_POLICY.json", id="ls-sha256"),
]


@pytest.mark.parametrize("command", AUDIT_PASSED)
def test_audit_mentions_pass(command: str) -> None:
    assert rc(command) == 0


# Защита не ослаблена: чтение в начале не прячет запись дальше, обёртки и подстановки идут в полную проверку.
STILL_DENIED = [
    pytest.param("grep x f; rm " + P, id="grep-потом-rm"),
    pytest.param("echo x | tee " + P, id="echo-tee"),
    pytest.param("echo x > " + P, id="echo-редирект"),
    pytest.param("echo x >> .agent/artifacts/GUARD_POLICY.sha256", id="echo-дозапись"),
    pytest.param("cat a | sed -i s/a/b/ " + P, id="cat-sed-i"),
    pytest.param("echo 'rm " + P + "' | bash", id="echo-в-bash"),
    pytest.param("echo $(rm " + P + ")", id="подстановка"),
    pytest.param("grep x f | xargs rm " + P, id="xargs"),
    pytest.param("cat <<EOF | sh\nrm " + P + "\nEOF", id="heredoc-в-sh"),
    pytest.param("rg --pre 'rm " + P + "' x .", id="rg-pre"),
    pytest.param("cp /tmp/x .agent/artifacts/", id="cp-в-папку-без-имени"),
]


@pytest.mark.parametrize("command", STILL_DENIED)
def test_real_writes_still_denied(command: str) -> None:
    assert rc(command) == 2


# Codex 10.11: опции, запускающие программу, склеиваются кавычками уже в оболочке
# (`--p''re` -> `--pre`); пропуск «только чтение» смотрит на раскавыченные слова.
QUOTE_GLUED_BYPASS = [
    pytest.param("rg --p''re rm x " + P, id="rg-pre-пустые-кавычки"),
    pytest.param('rg --p"re" rm x ' + P, id="rg-pre-двойные"),
    pytest.param('rg "--pre" rm x ' + P, id="rg-pre-в-кавычках"),
    pytest.param("rg --pre=rm x " + P, id="rg-pre-равно"),
    pytest.param("rg --pre-glob=x --pre rm x " + P, id="rg-pre-glob"),
    pytest.param("rg --hostname-bin=rm x " + P, id="rg-hostname-bin"),
    pytest.param("'rg' --pre rm x " + P, id="имя-в-кавычках"),
    pytest.param("r\\g --pre rm x " + P, id="имя-с-косой"),
    pytest.param("rg $'--pre' rm x " + P, id="ansi-c"),
    pytest.param("rg --pre rm x " + P, id="rg-pre-голое"),
    pytest.param("rg {--pre=rm,x} " + P, id="фигурные-скобки"),
    pytest.param("rg x " + P + " && rm " + P, id="rg-потом-rm"),
    pytest.param("rg 'unterminated rm " + P, id="незакрытая-кавычка"),
]


@pytest.mark.parametrize("command", QUOTE_GLUED_BYPASS)
def test_quote_glued_exec_options_are_denied(command: str) -> None:
    assert rc(command) == 2


# Codex 10.11, раунд 2: printf -v меняет кеш команд bash, опции -z/--search-zip запускают
# распаковщики, RIPGREP_CONFIG_PATH подмешивает чужие опции, diff -l запускает pr.
ROUND2_DENIED = [
    pytest.param("printf -v 'BASH_CMDS[rg]' %s /bin/rm; rg x " + P, id="printf-v-BASH_CMDS"),
    pytest.param("printf %s x; rm " + P, id="printf-потом-rm"),
    pytest.param("rg -z x " + P, id="rg-z"),
    pytest.param("rg -nz x " + P, id="rg-nz"),
    pytest.param("rg -zn x " + P, id="rg-zn"),
    pytest.param("rg --search-zip x " + P, id="rg-search-zip"),
    pytest.param("grep -nz x " + P, id="grep-nz"),
    pytest.param("diff -l a " + P, id="diff"),
    pytest.param("diff --paginate a " + P, id="diff-paginate"),
    pytest.param("BASH_ENV=/x cat " + P, id="env-префикс"),
    pytest.param("cat BASH_ENV " + P, id="слово-BASH_ENV"),
    pytest.param("cat ENV=x " + P, id="слово-ENV-равно"),
    pytest.param("hash -p /bin/rm rg; rg x " + P, id="hash"),
    pytest.param("alias rg=rm; rg x " + P, id="alias"),
    pytest.param("declare -x A=1; cat " + P, id="declare"),
    pytest.param("export A=1; cat " + P, id="export"),
    pytest.param("set -f; cat " + P, id="set"),
    pytest.param("shopt -s nullglob; cat " + P, id="shopt"),
    pytest.param("enable -n test; cat " + P, id="enable"),
    pytest.param("builtin cat " + P, id="builtin"),
    pytest.param("command cat " + P, id="command"),
    pytest.param("source x; cat " + P, id="source"),
    pytest.param(". x; cat " + P, id="точка"),
    pytest.param("eval x; cat " + P, id="eval"),
    pytest.param("exec cat " + P, id="exec"),
]


@pytest.mark.parametrize("command", ROUND2_DENIED)
def test_round2_no_read_only_skip(command: str) -> None:
    # Пропуска «только чтение» нет: решает функция модуля (команду не выполняем).
    assert not _hook().is_pure_read_only(command)


@pytest.mark.parametrize("command", [
    "printf -v 'BASH_CMDS[rg]' %s /bin/rm; rg x " + P + " > " + P,
    "rg -nz x " + P + " | tee " + P,
    "diff -l a " + P + " ; rm " + P,
])
def test_round2_denied_end_to_end(command: str) -> None:
    assert rc(command) == 2


ROUND2_PASSED = [
    pytest.param("rg foo src", id="rg"),
    pytest.param("grep -n x " + P, id="grep-n"),
    pytest.param("cat a | wc -l", id="cat-wc"),
    pytest.param("ls -la", id="ls"),
    pytest.param("cmp a b", id="cmp"),
    pytest.param("echo x " + P, id="echo"),
]


@pytest.mark.parametrize("command", ROUND2_PASSED)
def test_round2_passed(command: str) -> None:
    assert _hook().is_pure_read_only(command)
    assert rc(command) == 0


def test_ripgrep_config_env_denies_rg_only(monkeypatch) -> None:
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", "x")
    hook = _hook()
    assert not hook.is_pure_read_only("rg foo src")
    assert hook.is_pure_read_only("cat a")
    assert hook.is_pure_read_only("grep -n foo a")
    assert rc("rg foo src; rm " + P) == 2
    monkeypatch.delenv("RIPGREP_CONFIG_PATH")
    assert hook.is_pure_read_only("rg foo src")


QUOTED_PATTERN_PASSES = [
    pytest.param("grep 'GUARD_POLICY' " + P, id="grep-шаблон"),
    pytest.param("rg 'rm " + P + "' docs/", id="rg-шаблон-с-rm"),
    pytest.param("cat " + P, id="cat-политики"),
    pytest.param("rg -n -e 'rm GUARD_POLICY.json' .agent/artifacts/notes.txt", id="rg-флаги"),
]


@pytest.mark.parametrize("command", QUOTED_PATTERN_PASSES)
def test_quoted_policy_mentions_still_pass(command: str) -> None:
    assert rc(command) == 0


# Codex 10.11, круг 3: `test -v 'a[X]'` вычисляет индекс массива как арифметику (побочный эффект),
# склейка кавычек прячет маркер от поиска по исходной строке. Чёрный список заменён белым:
# `test`/`[` вне списка, у каждой программы разрешены только перечисленные флаги.
ROUND3_DENIED = [
    pytest.param("test -v 'a[BASH_''CMDS[rg]=0]'; rg --version", id="codex-круг-3"),
    pytest.param("test -v 'a[BASH_''CMDS[rg]=0]'; rg --version; echo rm " + P, id="codex-круг-3-с-политикой"),
    pytest.param("test -f x", id="test-f"),
    pytest.param("[ -f x ]", id="скобка"),
    pytest.param("cat BASH_''CMDS x", id="маркер-склеен-в-cat"),
    pytest.param("echo BASH_\"ENV\" x", id="маркер-склеен-в-echo"),
    pytest.param("cat BASH_ALIASES x", id="маркер-BASH_ALIASES"),
    pytest.param("cat EN\"V=x\" a", id="маркер-ENV-склеен"),
    pytest.param("grep -n x f BASH_'CMDS'", id="маркер-в-хвосте"),
    pytest.param("grep --unknown x f", id="grep-неизвестный-длинный"),
    pytest.param("grep -Z x f", id="grep-Z"),
    pytest.param("grep -P x f", id="grep-P"),
    pytest.param("grep -nZ x f", id="grep-склейка-с-чужой-буквой"),
    pytest.param("rg --version", id="rg-version"),
    pytest.param("rg -j4 x", id="rg-j"),
    pytest.param("rg --no-config x", id="rg-no-config"),
    pytest.param("rg --follow x", id="rg-follow"),
    pytest.param("rg -nz x", id="rg-nz"),
    pytest.param("cat -B a", id="cat-неизвестный"),
    pytest.param("cat --show-all a", id="cat-длинный"),
    pytest.param("ls -X", id="ls-неизвестный"),
    pytest.param("ls --color=always", id="ls-длинный"),
    pytest.param("ls -lZ", id="ls-склейка-чужая"),
    pytest.param("head -q a", id="head-q"),
    pytest.param("head -n x a", id="head-n-не-число"),
    pytest.param("tail -f a", id="tail-f"),
    pytest.param("wc -L a", id="wc-L"),
    pytest.param("stat -f a", id="stat-f"),
    pytest.param("sha256sum -c a", id="sha-флаг"),
    pytest.param("md5sum --check a", id="md5-флаг"),
    pytest.param("cmp -l a b", id="cmp-l"),
    pytest.param("echo -e x", id="echo-e"),
    pytest.param("pwd -P", id="pwd-флаг"),
    pytest.param("true --help", id="true-флаг"),
]


@pytest.mark.parametrize("command", ROUND3_DENIED)
def test_round3_whitelist_no_skip(command: str) -> None:
    assert not _hook().is_pure_read_only(command)


@pytest.mark.parametrize("command", [
    "test -v 'a[BASH_''CMDS[rg]=0]'; rg --version; echo rm " + P,
    "test -v 'a[BASH_''CMDS[rg]=0]'; rg --version; rm " + P,
])
def test_round3_denied_end_to_end(command: str) -> None:
    assert rc(command) == 2


ROUND3_PASSED = [
    pytest.param("rg -n foo src", id="rg-n"),
    pytest.param("rg -n -e 'a b' -g '*.py' src", id="rg-e-g"),
    pytest.param("rg --files --hidden --glob '*.md' docs", id="rg-длинные"),
    pytest.param("rg -inS foo", id="rg-склейка"),
    pytest.param("grep -rn x .", id="grep-rn"),
    pytest.param("grep -e x -e y f", id="grep-e"),
    pytest.param("grep --color=never -nH x f", id="grep-color"),
    pytest.param("egrep -c 'a|b' f", id="egrep"),
    pytest.param("cat a | wc -l", id="cat-wc"),
    pytest.param("cat -n a", id="cat-n"),
    pytest.param("ls -la", id="ls-la"),
    pytest.param("ls -lah docs", id="ls-lah"),
    pytest.param("head -n 5 f", id="head-n"),
    pytest.param("head -5 f", id="head-NUM"),
    pytest.param("tail -c 100 f", id="tail-c"),
    pytest.param("stat -c %s f", id="stat-c"),
    pytest.param("sha256sum f", id="sha256sum"),
    pytest.param("md5sum -- f", id="md5sum-двойной-дефис"),
    pytest.param("cmp -s a b", id="cmp-s"),
    pytest.param("echo -n hi", id="echo-n"),
    pytest.param("pwd", id="pwd"),
    pytest.param("true", id="true"),
]


@pytest.mark.parametrize("command", ROUND3_PASSED)
def test_round3_passed(command: str) -> None:
    assert _hook().is_pure_read_only(command)


@pytest.mark.parametrize("command", [
    "hermes", "hermes chat -Q -q hi", "hermes -m gpt-6-luna chat", "hermes -z 'hi'", "hermes --oneshot=hi",
    "/usr/local/bin/hermes --yolo", "timeout 60 hermes chat",
    "hw-secrets run --project p --env dev --source /f:KEY -- hermes chat -q hi",
    "hw-secrets run --project p --env dev -- codex exec hi", "hermes -m x", "hermes -p work", "hermes -r id",
    "hermes -c name", "hermes --toolsets web", "hermes > out -z hi", "hermes $OPTS chat -q hi", "hermes $OPTS -z hi",
    "hermes -m 2>/dev/null x chat", "hermes --mod x chat", "hermes $CMD", "hermes acp", "hermes -z hi 2> --version",
    "hermes --help=foo chat", "hermes --model= -z status", "hermes --model=x -z status", "hermes --version=1",
    "hermes --mod gateway chat", "hermes -z hi --version", "hermes chat -- --help", "hermes chat $OPTS --help",
    "hermes chat -Q --help=1", "hermes chat -Q", "hermes --yolo gateway status", "hermes chat -q --help hi",
    "hermes -m --help chat", "bash -c '>x codex exec hi'", "hermes $OPTS --help", "hermes `x` --help",
    "hw-secrets run --project p --env dev -- /opt/hermes chat", "hermes unknown --version",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['hermes', 'chat', '-q', 'hi'])\nEOF",
    "bash <<EOF\nhermes chat -q hi\nEOF", "python3 - <<'EOF'\nimport os\nos.system('hermes chat -q hi')\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['hermes', *extra])\nEOF",
    "hermes chat --model \"$MODEL\" -q hi",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', sys.argv[1], 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', opts['status'], 'x'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\ncmd = ['hermes', mode(), 'status']\nsubprocess.run(cmd)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes'] + extra + ['status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nos.execlp('hermes', 'hermes', sys.argv[1], 'status')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', f'{x}', 'status'])\nEOF",
    "hermes --model=\"$MODEL\" chat",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', ['hermes', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', ['x', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execlp('hermes', 'hermes')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.spawnvp(os.P_WAIT, 'hermes', ['hermes', sys.argv[1], 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nasyncio.create_subprocess_exec('hermes', 'chat')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run('hermes', shell=True)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run('hermes chat', shell=True)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv(sys.argv[1], ['hermes', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run(['timeout', '60', 'hermes', sys.argv[1], 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run([tool, 'hermes', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', ['status', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', argv)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.spawnlp(os.P_WAIT, 'hermes', 'gateway', 'chat')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run(['timeout', '60', 'hermes'])\nEOF",
    "hermes chat --query=\"$Q\"",
    "hermes -m '<model>' -q status",
    "hermes '>' gateway",
    "hermes \\> gateway",
    "hermes 2>x\"y z\" chat",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/hermes'), 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nmode = 'status'\nmode = 'chat'\nsubprocess.run(['hermes', mode])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nmode = 'status'\nmode = 'chat'\nsubprocess.run(f'hermes {mode}', shell=True)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\ncmd = ['hermes', 'status']\ncmd = ['hermes', 'chat']\nsubprocess.run(cmd)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nprog = 'ls'\nprog = 'codex'\nsubprocess.run([prog, 'hermes'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nsubprocess.run(f'{home}/bin/hermes chat', shell=True)\nEOF",
    "hermes chat --max-turns=\"$N\" -q hi",
    "hermes chat --max-turns --help",
    "hermes -r \"$S\"",
    "MODEL='gpt-6-luna -q'; hermes -m $MODEL status",
    "hermes --model=$MODEL status",
    "hermes -m \"x\"$M status",
    "hermes -m `m` status",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', 'gateway', 'status'], shell=True)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', 'gateway', 'status'], shell=flag)\nEOF",
    "set -- gpt-6-luna chat -q; hermes -m \"$@\" status",
    "hermes -m \"${a[@]}\" status",
    "hermes --model=\"$@\" status",
    "hermes -m {x,-q} status",
    "hermes -m \"x\"{,\\ -q} status",
    "hermes -m * status",
    "hermes -m {gpt-6-luna,chat,-q,hi,--} --help",
    "set -- gpt-6-luna chat -q hi --; hermes -m \"$@\" --help",
    "hermes chat --model=$M --help",
    "hermes chat -q {a,--} --help",
    "hermes \"sta\\tus\"",
    "hermes -m \"a ${@:1} b\" status",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/timeout'), '60', 'hermes', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/timeout'), '60', 'codex', 'exec', 'hermes'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([shutil.which('timeout'), '60', 'hermes', 'chat'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([shutil.which('hermes'), 'chat'])\nEOF",
    "set -- gpt-6-luna chat -q; hermes -m \"$\\\n@\" status",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run([*z, 'hermes status; codex exec'], shell=True)\nEOF",
    "hermes chat -q hi\r--help",
    "hermes -m x\r-q status",
    "codex\rexec hi",
    "hermes chat -q hi\r\r--help",
    "hermes chat -q hi \r--help",
    "hermes chat -q hi\r\r\r-h",
    "timeout 5 \rcodex exec hi",
    "hermes \r--help",
    "hermes \rstatus",
    "hermes gateway\rchat",
    "hermes chat -q hi --help\rfoo",
    "hermes gateway\r chat",
    "hermes chat -q hi --help\r",
    "hermes <<<\r -z gateway",
    "hermes status>(cat)",
    "hermes status<\\\n(true)",
    "hermes chat -q hi --help>\\\n\\\n(cat)",
    "hermes --usage-file \uff12</dev/null -z status",
    "hermes -m \u0662>x -z status",
    "hermes chat -q hi --help<(true)",
    "hermes -m x<(true) -z gateway",
    "hermes -m \r -z gateway",
    "hermes -m \r<<<x -z gateway",
    "hermes -m \r2> x -z gateway",
    "hermes > \rx -z gateway",
])
def test_hermes_sessions_are_denied(command):
    """#1124: платный Hermes мимо hw-run шёл бы мимо потолка."""
    assert rc(command) == 2


@pytest.mark.parametrize("command", [
    "hermes gateway run -q", "hermes logs gateway -q", "hermes config set x chat", "hermes skills search chat",
    "hermes -p work gateway status", "hermes gateway status 2>/dev/null",
    "setpriv --reuid hermes --regid hermes --init-groups -- id",
    "setpriv --reuid hermes -- hermes config set terminal.cwd /home/hermes",
    "setpriv --reuid hermes -- env HOME=/home/hermes hermes gateway status", "setpriv --reu hermes -- id",
    "setpriv --reuid hermes -- ls /home/hermes", "setpriv $OPTS -- hermes gateway status",
    "setpriv --reuid 2>/dev/null hermes --init-groups -- id", "setpriv --reuid hermes 2>/dev/null -- id",
    "hermes chat -Q --help", "setpriv --reuid hermes -- hermes chat --model gpt-6-luna --help",
    "hermes chat -q hi -h", "hermes --yolo --help", "hermes --help", "hermes chat --help", "hermes --version",
    "hermes gateway status", "hermes config show", "grep -n hermes roster.yaml",
    "hw-secrets names --project p --env dev", "journalctl -u hermes",
    "hw-secrets run --project p --env dev -- python3 -c 'print(1)'", "git log -- hermes", "stdbuf --out L ls",
    "ionice -tc 3 ls codex", "setpriv $OPTS --reuid hermes -- id", "setpriv $OPTS -- orca status",
    "timeout 2>/dev/null 60 ls codex", "bash 2>/dev/null -c 'ls codex'", "ls | xargs -n 1 echo codex",
    "sudo -u hermes id", "time -o codex ls", "setpriv --reuid=hermes -- chown hermes: f",
    "hw-secrets run --project codex --env dev -- id", "setpriv --nnp hermes config set user hermes",
    "setpriv --landlock-rule path-beneath:read-file:/home/hermes -- id",
    "setpriv --nnp -- env HOME=/home/hermes strace -f id",
    "hw-secrets run --project p --env dev -- hw-run task --agent hermes --write --prompt-file brief.txt",
    "hw-secrets run --project p --env dev -- grep -n hermes roster.yaml",
    "setpriv --nnp -- runuser -u hermes -- hermes gateway status", "sudo -u hermes -- id",
    "setpriv --nnp -- sudo -u hermes -- id", "setpriv --reuid=codex -- id",
    "hw-secrets run -- hw-run task --agent codex x", "setpriv --nnp -- hermes config set model codex",
    "setpriv --nnp -- strace -f hermes gateway status", "setpriv --nnp -- strace -f hermes config set user hermes",
    "flock /tmp/l ls codex", "hw-secrets run -- hermes gateway status", "hw-secrets list", "setsid -f sleep 5",
    "stdbuf -oL ls /home/hermes", "ionice -c 3 hermes gateway status", "setsid",
    "setpriv $OPTS bash -c 'hermes gateway status'", "setpriv $OPTS -- bash run.sh",
    "setpriv --pdeathsig KILL sleep 5", "setpriv --dump", "cat <<EOF\nсправка про службу\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['hermes', 'gateway', 'status'])\nEOF",
    "hermes chat --model \"$MODEL\" --help",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', '-p', profile, 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', 'config', 'set', key, value])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['grep', sys.argv[1], 'hermes'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\ncmd = ['hermes', 'gateway', 'status']\nsubprocess.run(cmd, check=True)\nEOF",
    "hermes chat --model=\"$MODEL\" --help",
    "hermes --model=\"$MODEL\" gateway status",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execlp('hermes', 'hermes', 'gateway', 'status')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', ['hermes', 'config', 'show'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.spawnvp(os.P_WAIT, 'hermes', ['hermes', 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nasyncio.create_subprocess_exec('hermes', 'gateway', 'status')\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run(['timeout', '60', 'hermes', 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nos.execv('/usr/bin/hermes', ['x', 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run(['systemctl', 'status', 'hermes'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nsubprocess.run(['sudo', '-u', 'hermes', 'id'])\nEOF",
    "hermes chat --query=\"$QUESTION\" --help",
    "hermes chat -q '2>4?' --help",
    "hermes -m '<model>' gateway status",
    "hermes 2>\"a b\" gateway status",
    "hermes >'o p' config show",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/hermes'), 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nmode = 'status'\nsubprocess.run(f'hermes {mode}', shell=True)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nsubprocess.run([f'{home}/bin/hermes', 'gateway', f'--log={x}'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, asyncio\nfrom pathlib import Path\nsubprocess.run(['ls', '/opt/hermes', x])\nEOF",
    "N=5; hermes chat --max-turns=\"$N\" --help",
    "hermes chat --max-turns \"$N\" --help",
    "hermes -r \"$S\" --help",
    "hermes -m \"$MODEL\" status",
    "hermes -m '$MODEL' status",
    "hermes --model=\"$(m)\" status",
    "hermes gateway $X",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run(['hermes', 'gateway', 'status'], shell=False)\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys\nsubprocess.run('hermes gateway status', shell=True)\nEOF",
    "hermes -m \"$*\" status",
    "hermes -m '*' status",
    "hermes gateway status \"$@\"",
    "hermes chat -q 'what is $@?' --help",
    "hermes chat -q \"what is \\$@?\" --help",
    "hermes \"sta\\\ntus\"",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/timeout'), '60', 'hermes', 'gateway', 'status'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([Path('/usr/bin/grep'), 'chat', '/opt/hermes'])\nEOF",
    "python3 - <<'EOF'\nimport os, subprocess, sys, shutil\nfrom pathlib import Path\nsubprocess.run([shutil.which('hermes'), 'gateway', 'status'])\nEOF",
    "hermes gateway status\r\n",
    "hermes chat -q='price $5' --help",
    'hermes chat -q="$Q" --help',
])
def test_hermes_service_and_plain_commands_pass(command):
    assert rc(command) == 0
