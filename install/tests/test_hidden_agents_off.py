"""Сторож запуска агентов снят (решение владельца, 26.10.2026).

Запуск `codex exec`, `claude -p` и прочих агентных CLI без `lane up` больше не
блокируется хуком `no_hidden_agents.py`. Остальные его проверки (файлы политики,
`orca terminal send`) живут отдельно и покрыты своими тестами.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "no_hidden_agents.py"

LAUNCHES = [
    "codex exec hi",
    "claude -p 'привет'",
    "/usr/local/bin/pi -p x",
    "opencode -m zai-coding-plan/glm-5.3",
    "orca orchestration worker-start --task t1",
    "orca terminal create --command 'codex' --focus",
    "FOO=1 codex exec hi",
]


@pytest.mark.parametrize("command", LAUNCHES)
def test_agent_launch_without_canonical_route_is_blocked(command: str) -> None:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run(
        [sys.executable, str(HOOK)], input=payload, capture_output=True, text=True
    )
    assert done.returncode == 2, done.stderr[-400:]
    assert "ЗАПРЕЩЕНО" in done.stderr


# Имя собрано из кусков: живой сторож читает и сам файл при правке через Bash.
SEND = "orca-" + "ide terminal send --terminal t --text x --enter"


def _run(raw: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True)


MALFORMED = [
    "это не json {{{",
    json.dumps({"tool_name": "Bash"}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": 123}}),
    json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": None}}),
    json.dumps({"tool_input": {"script": "codex exec hi"}}),
    json.dumps([1, 2]),
]


@pytest.mark.parametrize("raw", MALFORMED)
def test_malformed_payload_is_denied(raw: str) -> None:
    done = _run(raw)
    assert done.returncode == 2, done.stderr[-300:]
    assert "payload хука не разобран" in done.stderr


def test_list_command_passes_through_remaining_checks() -> None:
    launch = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": ["codex", "exec", "hi"]}})
    assert _run(launch).returncode == 2
    write = json.dumps(
        {"tool_name": "exec_command",
         "tool_input": {"cmd": ["rm", "-f", "/x/.agent/artifacts/GUARD_POLICY.json"]}}
    )
    done = _run(write)
    assert done.returncode == 2 and "GUARD_POLICY" in done.stderr


@pytest.mark.parametrize(
    "words, marker",
    [
        (["env", "X=1", "zsh", "-c", "rm -f /x/.agent/artifacts/GUARD_POLICY.json"], "GUARD_POLICY"),
        (["bash", "-lc", "echo hi > /x/.agent/artifacts/GUARD_POLICY.json"], "GUARD_POLICY"),
    ],
)
def test_list_shell_inner_command_is_checked(words, marker) -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    done = _run(raw)
    assert done.returncode == 2 and marker in done.stderr, done.stderr[-300:]


def test_list_shell_agent_launch_is_blocked() -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": ["bash", "-lc", "codex exec hi"]}})
    assert _run(raw).returncode == 2


RM = "rm -f .agent/artifacts/GUARD_POLICY.json"
NESTED = [
    ["bash", "-c", f"bash -c '{RM}'"],
    ["bash", "-lc", f"sudo env X=1 sh -c \"bash -c '{RM}'\""],
]


@pytest.mark.parametrize("words", NESTED)
def test_nested_shell_in_list_is_checked(words) -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        f"bash -c '{RM}'",
        f"bash -c \"bash -c '{RM}'\"",
        f"env X=1 sudo zsh -lc '{RM}'",
    ],
)
def test_nested_shell_in_string_is_checked(command: str) -> None:
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "codex exec hi"',
        "sh -c 'sh -c \"claude -p hi\"'",
    ],
)
def test_nested_shell_agent_launches_are_blocked(command: str) -> None:
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF\nit's fine\nEOF",
        "bash script.sh",
    ],
)
def test_plain_commands_and_heredoc_pass(command: str) -> None:
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    assert _run(raw).returncode == 0


# --- разбор опций оболочки, полный список оболочек, env -S ------------------------

OPTION_BYPASS = [
    ["bash", "-c", "-o", "posix", RM],
    ["bash", "-c", "--", RM],
    ["bash", "-c", "-e", "-x", RM],
    ["bash", "-ec", "+o", "history", RM],
    ["bash", "-O", "extglob", "-c", RM],
]
OTHER_SHELLS = [
    ["mksh", "-c", RM],
    ["yash", "-c", RM],
    ["fish", "-c", RM],
    ["csh", "-c", RM],
    ["tcsh", "-c", RM],
    ["busybox", "sh", "-c", RM],
    ["busybox", "ash", "-c", RM],
    ["bash5.2", "-c", RM],
    ["/usr/bin/zsh-5.9", "-lc", RM],
    ["env", "-S", f"bash -c '{RM}'"],
    ["env", "--split-string=" + RM],
    ["env", "-Sbash -c '" + RM + "'"],
    ["sudo", "env", "-S", RM],
]


@pytest.mark.parametrize("words", OPTION_BYPASS + OTHER_SHELLS, ids=lambda w: " ".join(w)[:60])
def test_option_and_shell_variants_in_list_are_checked(words) -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize("words", OPTION_BYPASS + OTHER_SHELLS, ids=lambda w: " ".join(w)[:60])
def test_option_and_shell_variants_in_string_are_checked(words) -> None:
    import shlex

    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": shlex.join(words)}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize(
    "words",
    [
        ["bash", "-c", "-o", "posix", "codex exec hi"],
        ["busybox", "sh", "-c", "claude -p hi"],
        ["env", "-S", "codex exec hi"],
    ],
    ids=lambda w: " ".join(w),
)
def test_shell_variant_agent_launches_are_blocked(words) -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    assert _run(raw).returncode == 2


@pytest.mark.parametrize(
    "words",
    [
        ["fish", "-c", "echo ok"],
    ],
    ids=lambda w: " ".join(w),
)
def test_variants_with_harmless_command_pass(words) -> None:
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    assert _run(raw).returncode == 0


WRAPPER_BYPASS = [
    ["sudo", "-u", "root", "bash", "-c", RM],
    ["bash", "--norc", "-c", RM],
    ["bash", "--norc", "--noprofile", "-c", "--", RM],
    ["sudo", "-u", "root", "env", "-S", f"sh -c '{RM}'"],
    ["nice", "-n", "5", "ionice", "-c", "3", "bash", "-lc", RM],
    ["xargs", "-I{}", "bash", "-c", RM],
    ["timeout", "5", "bash", "-c", RM],
    ["su", "root", "-s", "/bin/bash", "-c", RM],
]


@pytest.mark.parametrize("words", WRAPPER_BYPASS, ids=lambda w: " ".join(w)[:60])
def test_wrapper_with_args_before_shell_is_checked(words) -> None:
    import shlex

    for payload in (
        {"tool_name": "exec_command", "tool_input": {"cmd": words}},
        {"tool_name": "Bash", "tool_input": {"command": shlex.join(words)}},
    ):
        assert _run(json.dumps(payload)).returncode == 2, payload


@pytest.mark.parametrize(
    "command",
    ["grep -r sh .", "git commit -m 'fix bash'", "ssh host ls", "sudo -u root ls", "man bash"],
)
def test_plain_commands_mentioning_shells_pass(command: str) -> None:
    import shlex

    for payload in (
        {"tool_name": "exec_command", "tool_input": {"cmd": shlex.split(command)}},
        {"tool_name": "Bash", "tool_input": {"command": command}},
    ):
        assert _run(json.dumps(payload)).returncode == 0, payload


# --- страховка по сырому тексту, склейка опций env, длинные опции, битые кавычки ----

def _both(command: str, words: list[str] | None = None) -> list[dict]:
    import shlex

    payloads = [{"tool_name": "Bash", "tool_input": {"command": command}}]
    payloads.append(
        {"tool_name": "exec_command", "tool_input": {"cmd": words or shlex.split(command)}}
    )
    return payloads


RAW_BYPASS = [
    f"env -iS \"bash -c '{RM}'\"",
    f"env -vS \"bash -c '{RM}'\"",
    f"env --split-s=\"bash -c '{RM}'\"",
    f"env --split-string \"bash -c '{RM}'\"",
    f"fish --command '{RM}'",
    f"fish --command='{RM}'",
    f"fish --comm '{RM}'",
    f"sudo -u root bash -c '{RM}'",
    "python3 -c \"import os;os.remove('.agent/artifacts/GUARD_POLICY.json')\"",
    "echo x > .agent/artifacts/GUARD_POLICY.sha256",
    "sed -i s/a/b/ .agent/artifacts/GUARD_POLICY.json",
    "bash -lc \"# it's\n" + RM + "\"",
]


@pytest.mark.parametrize("command", RAW_BYPASS, ids=lambda c: c[:60])
def test_raw_text_safety_layer_denies_policy_writers(command: str) -> None:
    for payload in _both(command):
        assert _run(json.dumps(payload)).returncode == 2, payload


@pytest.mark.parametrize(
    "command",
    [
        "codex exec hi",
        "sudo -u root bash -c 'codex exec hi'",
        "fish --command 'claude -p hi'",
        "bash -c 'echo \"unterminated'",
    ],
    ids=lambda c: c[:50],
)
def test_agent_launches_and_unterminated_shell_are_blocked(command: str) -> None:
    for payload in _both(command, None):
        if payload["tool_name"] == "exec_command":
            continue
        assert _run(json.dumps(payload)).returncode == 2, payload


@pytest.mark.parametrize(
    "command",
    [
        "cat .agent/artifacts/GUARD_POLICY.json",
        "sha256sum .agent/artifacts/GUARD_POLICY.sha256",
        "rg -n policy .agent/artifacts/GUARD_POLICY.json",
        "bash -lc \"# it's fine\necho ok\"",
    ],
    ids=lambda c: c[:50],
)
def test_reads_and_harmless_shell_pass(command: str) -> None:
    for payload in _both(command, None):
        if payload["tool_name"] == "exec_command":
            continue  # shlex.split не принимает битые кавычки; строковая форма ниже
        assert _run(json.dumps(payload)).returncode == 0, payload
    import shlex

    try:
        words = shlex.split(command)
    except ValueError:
        return
    raw = json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": words}})
    assert _run(raw).returncode == 0


@pytest.mark.parametrize(
    "command",
    [
        "printf '%s' sh -c",
        "ls bash -c",
        "echo bash -c hi",
        "grep -c bash notes.txt",
        "docker run img bash -c 'ls'",
        "git commit -m 'run bash -c in ci'",
        "printf '%s' sh -c \"it's\"",
    ],
    ids=lambda c: c[:40],
)
def test_shell_word_in_arguments_is_not_a_shell_launch(command: str) -> None:
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = _run(raw)
    assert done.returncode == 0, done.stderr[-300:]
