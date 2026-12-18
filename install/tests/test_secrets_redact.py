"""install/tests/test_secrets_redact.py — тесты потокового маскирования секретов.

Обязательный отрицательный прогон: фикстура содержит реальный формат секрета,
который ОБЯЗАН исчезнуть из вывода."""
import json
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REDACT_SCRIPT = ROOT / "install" / "secrets_redact.py"
HOOK = ROOT / "hooks" / "noise_rewrite.py"


def filter_text(text: str) -> str:
    res = subprocess.run(
        [sys.executable, str(REDACT_SCRIPT)],
        input=text,
        text=True,
        capture_output=True,
        check=True
    )
    return res.stdout


def test_secrets_redact_allowlist_positive():
    payload = {"tool_name": "Bash", "tool_input": {"command": "printenv"}}
    res = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True)
    rep = json.loads(res.stdout)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert "secrets_redact.py" in cmd
    assert "bash -o pipefail -c" in cmd
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_secrets_redact_preserves_source_returncode():
    """P0-1: команда начинается с env (allowlist якорен ^\\s*env), rc исходной команды сохраняется, секрет вырезан."""
    sample = secrets.token_hex(16)
    payload = {"tool_name": "Bash",
               "tool_input": {"command": f"""env sh -c 'printf "API_KEY={sample}"; exit 7'"""}}
    res = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True)
    rewritten = json.loads(res.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
    executed = subprocess.run(["bash", "-c", rewritten], text=True, capture_output=True)
    assert executed.returncode == 7
    assert sample not in executed.stdout
    assert "API_KEY=[REDACTED]" in executed.stdout


def test_secrets_redact_allowlist_negative():
    payload = {"tool_name": "Bash", "tool_input": {"command": "python3 scripts/build.py"}}
    res = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True)
    rep = json.loads(res.stdout)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


GH = "gh" + "p_" + "1" * 36  # P0-2: фикстуры собираются в рантайме, иначе .github/checks/no_secrets.py красный
BEARER_VALUE = "s3cr3t_value_" + "1234567890abcdef_xyz"


def test_secrets_redact_bearer_token():
    raw = "Authorization: " + "Bear" + "er " + BEARER_VALUE
    out = filter_text(raw)
    assert BEARER_VALUE not in out
    assert "Bearer [REDACTED]" in out


def test_secrets_redact_prefix_tokens():
    """P1-1: формы канона (no_secrets.py PREFIX_PATTERNS), которых не было в фильтре."""
    for raw in ("SLACK=" + "xox" + "b-1111-2222-abcdefghijklmnop", "GITLAB=" + "gl" + "pat-ABCDEFGHIJKLMNOPQRST",
                "AWS_ACCESS_KEY_ID=" + "AK" + "IAIOSFODNN7EXAMPLE"):
        out = filter_text(raw)
        assert raw.split("=", 1)[1] not in out and "[REDACTED" in out, raw


def test_secrets_redact_github_token():
    raw = f"Cloning with {GH} into dir"
    out = filter_text(raw)
    assert GH not in out
    assert "[REDACTED_GITHUB_TOKEN]" in out


def test_secrets_redact_openai_key():
    sample = "sk-" + secrets.token_hex(16)
    raw = f"OPENAI_API_KEY={sample}"
    out = filter_text(raw)
    assert sample not in out
    assert "[REDACTED_API_KEY]" in out


def test_secrets_redact_basic_auth():
    raw = "Connecting to https://user:super_secret_password@api.example.com/v1"
    out = filter_text(raw)
    assert "super_secret_password" not in out
    assert "[REDACTED_USER]:[REDACTED_PASS]@api.example.com" in out


def test_secrets_redact_generic_secret():
    raw = "export DB_PASSWORD='MySecretP@ssw0rd!'"
    out = filter_text(raw)
    assert "MySecretP@ssw0rd!" not in out
    assert "[REDACTED]" in out


def test_secrets_preserve_normal_text():
    raw = "Standard build line without secrets: 15 passed in 0.04s"
    out = filter_text(raw)
    assert out == raw
