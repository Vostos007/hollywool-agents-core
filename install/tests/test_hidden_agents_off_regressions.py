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
