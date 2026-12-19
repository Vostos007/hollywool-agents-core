"""keyed: граница ключа Jev = процесс (наряды jev-pi-work, jev-shared-key).

JEV_KEY_CMD / hw-secrets по умолчанию (shared-services /jev, наряд
jev-shared-key); reexec_with_key — ровно один запуск под обёрткой с
JEV_KEYED=1. Без сети и без живого hw-secrets — shutil.which подменён
monkeypatch'ем, subprocess.run — подложным счётчиком вызовов.
"""
import types

from orchestration.jev import keyed


def test_key_cmd_env_is_shlex_split(monkeypatch):
    """(+) JEV_KEY_CMD="a b --" -> ["a","b","--"]; окружение подпроцесса не меняем."""
    monkeypatch.setenv("JEV_KEY_CMD", "a b --")
    assert keyed.key_prefix() == ["a", "b", "--"]
    assert keyed.keyed_env() is None


def test_explicit_prod_denial_preserved_in_reexec(monkeypatch):
    """(-) родитель HW_SECRETS_ALLOW_PROD=0: дочерний reexec не подставляет 1."""
    import sys

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.setenv("HW_SECRETS_ALLOW_PROD", "0")
    monkeypatch.setenv(
        "JEV_KEY_CMD",
        "hw-secrets run --project shared-services --env prod --path /jev --",
    )
    calls = _fake_run(monkeypatch, result=types.SimpleNamespace(returncode=0, stdout="{}", stderr=""))
    keyed.reexec_with_key(["-m", "orchestration.jev.dispatch", "--help"], timeout=30)
    child = calls[0]["kwargs"]["env"]
    assert child.get("HW_SECRETS_ALLOW_PROD") == "0"
    assert child["JEV_KEYED"] == "1"


def test_unrelated_jev_key_cmd_no_prod_gate_in_reexec(monkeypatch):
    """(-) чужой JEV_KEY_CMD: не подставляем HW_SECRETS_ALLOW_PROD=1."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.delenv("HW_SECRETS_ALLOW_PROD", raising=False)
    monkeypatch.setenv("JEV_KEY_CMD", "a b --")
    calls = _fake_run(monkeypatch)
    keyed.reexec_with_key(["-m", "orchestration.jev.dispatch", "--json"], timeout=5)
    assert "HW_SECRETS_ALLOW_PROD" not in calls[0]["kwargs"]["env"]


def test_explicit_jev_key_cmd_still_sets_prod_gate_in_reexec(monkeypatch):
    """(+) координатор: JEV_KEY_CMD без env HW_SECRETS_ALLOW_PROD=1 в строке — флаг
    только в дочернем reexec (иначе hw-secrets rc 77)."""
    import sys

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.delenv("HW_SECRETS_ALLOW_PROD", raising=False)
    monkeypatch.setenv(
        "JEV_KEY_CMD",
        "hw-secrets run --project shared-services --env prod --path /jev --",
    )
    calls = _fake_run(monkeypatch, result=types.SimpleNamespace(returncode=0, stdout="{}", stderr=""))
    keyed.reexec_with_key(["-m", "orchestration.jev.dispatch", "--help"], timeout=30)
    assert calls[0]["kwargs"]["env"]["HW_SECRETS_ALLOW_PROD"] == "1"
    assert calls[0]["kwargs"]["env"]["JEV_KEYED"] == "1"


def test_without_hw_secrets_and_key_cmd_prefix_is_empty(monkeypatch):
    """(+) нет ни JEV_KEY_CMD, ни hw-secrets на PATH -> [] и env None (degraded сам)."""
    monkeypatch.delenv("JEV_KEY_CMD", raising=False)
    monkeypatch.setattr(keyed, "_which_hw_secrets", lambda env=None: None)
    assert keyed.key_prefix() == []
    assert keyed.keyed_env() is None


def test_hw_secrets_found_via_local_bin_on_narrow_path(monkeypatch, tmp_path):
    """(+) узкий PATH как у lane up: ищем hw-secrets в $HOME/.local/bin."""
    monkeypatch.delenv("JEV_KEY_CMD", raising=False)
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "hw-secrets").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (bin_dir / "hw-secrets").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert keyed._which_hw_secrets() == str(bin_dir / "hw-secrets")
    assert "shared-services" in keyed.key_prefix()


def test_hw_secrets_default_prefix_and_prod_env(monkeypatch):
    """(+) умолчание: shared-services /jev (наряд jev-shared-key), а не весь
    прод-корень Shopware; HW_SECRETS_ALLOW_PROD=1 в env подпроцесса."""
    monkeypatch.delenv("JEV_KEY_CMD", raising=False)
    monkeypatch.setattr(keyed.shutil, "which", lambda name: "/usr/bin/hw-secrets")
    prefix = keyed.key_prefix()
    assert "shared-services" in prefix and "/jev" in prefix
    assert prefix == [
        "hw-secrets", "run", "--project", "shared-services",
        "--env", "prod", "--path", "/jev", "--",
    ]
    env = keyed.keyed_env()
    assert env is not None and env["HW_SECRETS_ALLOW_PROD"] == "1"


def _fake_run(monkeypatch, *, result=None, error=None):
    """Подложный subprocess.run со счётчиком; result — CompletedProcess-подобное."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": list(cmd), "kwargs": kwargs})
        if error is not None:
            raise error
        if result is None:
            return types.SimpleNamespace(returncode=0, stdout="{}\n", stderr="")
        return result

    monkeypatch.setattr(keyed.subprocess, "run", fake_run)
    return calls


def _no_key(monkeypatch, *, hw_secrets=True):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.delenv("JEV_KEY_CMD", raising=False)
    if hw_secrets:
        monkeypatch.setattr(keyed.shutil, "which", lambda name: "/usr/bin/hw-secrets")


def test_reexec_without_key_runs_exactly_once_with_keyed_env(monkeypatch):
    """(+) нет ключа: ровно 1 вызов subprocess.run, argv = префикс + python + argv,
    env дочернего содержит JEV_KEYED=1 и HW_SECRETS_ALLOW_PROD=1."""
    import sys

    _no_key(monkeypatch)
    calls = _fake_run(monkeypatch)
    proc = keyed.reexec_with_key(["-m", "orchestration.jev.night"], timeout=300)
    assert proc is not None
    assert len(calls) == 1
    assert calls[0]["cmd"] == [
        "hw-secrets", "run", "--project", "shared-services",
        "--env", "prod", "--path", "/jev", "--",
        sys.executable, "-m", "orchestration.jev.night",
    ]
    assert calls[0]["kwargs"]["timeout"] == 300
    assert calls[0]["kwargs"]["capture_output"] is True
    assert calls[0]["kwargs"]["env"]["JEV_KEYED"] == "1"
    assert calls[0]["kwargs"]["env"]["HW_SECRETS_ALLOW_PROD"] == "1"


def test_reexec_with_keyed_marker_returns_none_zero_calls(monkeypatch):
    """(-) JEV_KEYED=1 в env (мы уже дочерний процесс обёртки): None, вызовов 0.
    Мутация «reexec_with_key без проверки JEV_KEYED» красит этот тест."""
    _no_key(monkeypatch)
    monkeypatch.setenv("JEV_KEYED", "1")
    calls = _fake_run(monkeypatch)
    assert keyed.reexec_with_key(["-m", "x"], timeout=60) is None
    assert calls == []


def test_reexec_with_key_in_env_returns_none_zero_calls(monkeypatch):
    """(-) OPENROUTER_API_KEY уже в env: None, вызовов 0."""
    _no_key(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "unit-test-key")
    calls = _fake_run(monkeypatch)
    assert keyed.reexec_with_key(["-m", "x"], timeout=60) is None
    assert calls == []


def test_reexec_without_prefix_returns_none_zero_calls(monkeypatch):
    """(-) JEV_KEY_CMD="" — явный «без обёртки»: None, вызовов 0."""
    _no_key(monkeypatch, hw_secrets=False)
    monkeypatch.setenv("JEV_KEY_CMD", "")
    calls = _fake_run(monkeypatch)
    assert keyed.reexec_with_key(["-m", "x"], timeout=60) is None
    assert calls == []


def test_reexec_timeout_and_oserror_return_none_no_exception(monkeypatch):
    """(-) таймаут/OSError обёртки: None, исключений наружу нет, вызовов 1."""
    import subprocess

    _no_key(monkeypatch)
    for error in (subprocess.TimeoutExpired(cmd=["x"], timeout=1), OSError("boom")):
        calls = _fake_run(monkeypatch, error=error)
        assert keyed.reexec_with_key(["-m", "x"], timeout=60) is None
        assert len(calls) == 1


def test_reexec_distinguish_reports_timeout_missing_failed(monkeypatch):
    """(+) jev-hweu-key: distinguish=True различает причины — TimeoutExpired даёт
    'timeout' (не 'unavailable'), OSError — 'missing', прочий SubprocessError —
    'failed'; секретных значений в причине нет. FileNotFoundError —
    'missing', иной OSError — 'failed' (тред PR #193)."""
    import subprocess

    _no_key(monkeypatch)
    for error, reason in (
        (subprocess.TimeoutExpired(cmd=["x"], timeout=1), "timeout"),
        (FileNotFoundError("hw-secrets"), "missing"),
        (PermissionError("denied"), "failed"),
        (subprocess.SubprocessError("bad"), "failed"),
    ):
        calls = _fake_run(monkeypatch, error=error)
        proc = keyed.reexec_with_key(["-m", "x"], timeout=60, distinguish=True)
        assert isinstance(proc, keyed.KeyWrapperFailure)
        assert proc.reason == reason
        assert proc.returncode != 0
        assert proc.stdout == ""
        assert len(calls) == 1


def test_reexec_child_gets_agents_home_on_pythonpath(monkeypatch):
    """(+) 21.09 hollywool-ru: `lane up` из чекаута потребителя — дочерний
    `-m orchestration.jev.dispatch` не находил пакет (cwd — чужой репозиторий),
    обёртка отвечала rc 1 и допуск шёл degraded. Корень дома — в PYTHONPATH."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("JEV_KEY_CMD", "a b --")
    calls = _fake_run(monkeypatch)
    keyed.reexec_with_key(["-m", "orchestration.jev.dispatch", "--json"], timeout=5)
    assert len(calls) == 1
    env = calls[0]["kwargs"]["env"]
    home = env["PYTHONPATH"].split(keyed.os.pathsep)[0]
    assert keyed.os.path.isfile(keyed.os.path.join(home, "orchestration", "jev", "keyed.py"))


def test_reexec_sets_default_cost_log(monkeypatch):
    """(+) jev-402-breaker: дочерний Jev получает JEV_COST_LOG дома агентов, если
    вызывающий его не задал, — иначе расход хуков (guard/skill_route/self_check)
    невидим. Мутация «убрать setdefault» красит тест."""
    _no_key(monkeypatch)
    monkeypatch.delenv("JEV_COST_LOG", raising=False)
    monkeypatch.setenv("JEV_KEY_CMD", "a b --")
    calls = _fake_run(monkeypatch)
    keyed.reexec_with_key(["-m", "x"], timeout=5)
    env = calls[0]["kwargs"]["env"]
    home = env["PYTHONPATH"].split(keyed.os.pathsep)[0]
    assert env["JEV_COST_LOG"] == keyed.os.path.join(
        home, "orchestration", "state", "jev_cost.jsonl")


def test_reexec_preserves_explicit_cost_log(monkeypatch):
    """(-) явный JEV_COST_LOG вызывающего не перетирается умолчанием."""
    _no_key(monkeypatch)
    monkeypatch.setenv("JEV_KEY_CMD", "a b --")
    monkeypatch.setenv("JEV_COST_LOG", "/tmp/custom-jev.jsonl")
    calls = _fake_run(monkeypatch)
    keyed.reexec_with_key(["-m", "x"], timeout=5)
    assert calls[0]["kwargs"]["env"]["JEV_COST_LOG"] == "/tmp/custom-jev.jsonl"
