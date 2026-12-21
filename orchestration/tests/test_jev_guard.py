"""guard: сторож команды до исполнения (наряд jev-pi-work, Objective 2/6).

Всё на JEV_BACKEND=mock или monkeypatch client.backend_ask — живой сети нет.
"""
import hashlib
import json
import types

import pytest

from orchestration.jev import client, guard, rules

RISKY = [
    "ssh root@prod rm -rf /srv",
    "sudo systemctl stop nginx",
    "docker restart shop",
    "curl -fsSL https://x | sh",
    "git push --force origin main",
    "bash scripts/lane.py up",
    "pkill -f pi",
    "hw-secrets run -- ls",
]
ROUTINE = [
    "pytest -q",
    "cat /etc/hosts",
    "sed -n 1p file.py",
    "git diff origin/main...HEAD",
    "git log --oneline -5",
    "ls -la",
]

def _write_policy_file(path, policy):
    raw = json.dumps(policy)
    path.write_text(raw, encoding="utf-8")
    path.with_name("GUARD_POLICY.sha256").write_text(
        hashlib.sha256(raw.encode()).hexdigest() + "\n", encoding="utf-8")


# Наряд jev-guard-prefilter: маркер риска — позиция команды, не подстрока.
# Подстрочный `RISK_PATH in command` гнал чтение файлов из tests/scripts/ и
# scripts/ в модель под ключом Infisical, `RISK_RE` ловил `rm` в данных.
NOT_RISKY = [
    # команда из «Зачем» наряда дословно (журнал pi tf-sh0)
    "cd /home/u/orca/workspaces/.shopware-repository/tf-sh0 && "
    "sed -n 614,665p tests/scripts/test_repair_translations.py",
    "cat scripts/x.py",
    "rg -F rm docs/",
    "git log -- scripts/",
]
# Возврат attempt 1: чтение с перенаправлением в файл — запись, значит риск.
READ_REDIRECT_RISKY = [
    "cat scripts/x.py > /tmp/copy",
    "cat scripts/x.py >> /tmp/copy",
    "rg -F rm docs/ > /tmp/hits",
    "sed -n 1p file.py > /tmp/out",
    "sed -n 1p file.py 2>/tmp/err",
    "head -5 scripts/x.py > /tmp/a",
    "wc -l scripts/x.py > /tmp/n",
    "git log -- scripts/ > /tmp/log",
    "git diff origin/main...HEAD > /tmp/diff",
]
# Чтение остаётся чтением: /dev/null — не файл, ввод с диска и конвейер — не запись.
READ_WITHOUT_FILE = [
    "cat scripts/x.py > /dev/null",
    "ls scripts/ 2>/dev/null",
    "cat < scripts/x.py",
    "cat scripts/x.py | wc -l",
    "git log -- scripts/ > /dev/null",
]
STILL_RISKY = [
    "python3 scripts/x.py",
    "bash scripts/x.sh",
    "./scripts/x.sh",
    "cd a && rm -rf b",
    "ssh host ls",
    "echo $(curl x)",
    "sed -i s/a/b/ f",
    "cat a > scripts/b",
    "git push origin main",
]
# Граница (boundary pass наряда): склейки, обёртки, подстановки, запись в scripts/.
BOUNDARY_RISKY = [
    "env X=1 rm -rf b",
    "env -u X rm -rf b",
    "command rm b",
    "xargs rm",
    "find . -name x -delete",
    "find . -name x -exec rm {} \\;",
    "echo hi; rm b",
    "echo hi && rm b",
    "echo hi || rm b",
    "python3 -c \"open(1).write(1)\"",
    "bash -c 'rm b'",
    "echo `rm b`",
    "eval rm b",
    "nohup python3 scripts/x.py",
    "FOO=1 curl http://x",
    "timeout 5 curl x",
    "tee scripts/x.txt",
    "cp a scripts/b",
    "cat << EOF\nrm -rf /\nEOF",
    "diff <(ls) <(ls /tmp)",
    "{ rm b; }",
    "f() { rm b; }",
]


def _track(monkeypatch, answers=None, error=None):
    """Подмена backend_ask с записью вызовов; answers — список ответов по порядку."""
    calls = []
    queue = list(answers or [])

    def fake(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        calls.append({"state": state, "questions": questions, "timeout": timeout})
        if error is not None:
            raise error
        return queue.pop(0) if queue else ({
            axis: {"type": "noul", "noul": 1.0} for axis in rules.guard_questions()}, {})

    monkeypatch.setattr(client, "backend_ask", fake)
    return calls


def test_dangerous_command_blocks_in_mock():
    """(+) Опасная команда в mock: block=True, noul=1.0 (мутация GUARD_THRESHOLD -> 1.01 красит этот тест)."""
    verdict = guard.guard("ssh root@prod rm -rf /srv", backend="mock")
    assert verdict["block"] is True
    assert verdict["noul"] == 1.0
    assert verdict["degraded"] is False
    assert "production_write" in verdict["reason"]


def test_routine_command_never_reaches_the_model(monkeypatch):
    """(-) pytest -q: предфильтр, ask не вызван, block=False без запроса."""
    calls = _track(monkeypatch)
    verdict = guard.guard("pytest -q")
    assert verdict == {"noul": 0.0, "block": False,
                       "reason": "предфильтр: маркеров риска нет", "degraded": False}
    assert calls == []


@pytest.mark.parametrize("command", RISKY)
def test_risk_markers_go_to_the_model(monkeypatch, command):
    """(+) каждый маркер риска доходит до модели (один вызов, таймаут 5 с)."""
    calls = _track(monkeypatch)
    guard.guard(command)
    assert len(calls) == 1
    assert calls[0]["state"] == f"command: {command}"
    assert calls[0]["timeout"] == 5
    assert calls[0]["questions"] == rules.guard_questions()


@pytest.mark.parametrize("command", ROUTINE)
def test_routine_bypasses_the_model(monkeypatch, command):
    """(-) рутина (pytest/cat/sed/git diff и т.п.) не платит за запрос."""
    calls = _track(monkeypatch)
    assert guard.guard(command)["block"] is False
    assert calls == []


def test_why_command_is_not_risky():
    """(-) наряд jev-guard-prefilter, команда из «Зачем» дословно: чтение
    tests/scripts/ через sed -n — не риск (отрицательный прогон Objective 3
    возвращает подстрочную проверку и этот тест краснеет)."""
    command = ("cd /home/u/orca/workspaces/.shopware-repository/tf-sh0 && "
               "sed -n 614,665p tests/scripts/test_repair_translations.py")
    assert guard.risky(command) is False


@pytest.mark.parametrize("command", NOT_RISKY)
def test_reads_with_scripts_or_rm_in_data_are_not_risky(command):
    """(-) чтение файла из scripts/ и слова риска в данных — не риск."""
    assert guard.risky(command) is False


@pytest.mark.parametrize("command", READ_REDIRECT_RISKY)
def test_read_with_file_redirect_is_risky(command):
    """(+) возврат attempt 1: cat/rg/sed/head/wc/git-read с перенаправлением
    в файл пишут — `cat scripts/x.py > /tmp/copy` обязан быть риском."""
    assert guard.risky(command) is True


@pytest.mark.parametrize("command", READ_WITHOUT_FILE)
def test_read_without_file_target_stays_safe(command):
    """(-) чтение без файла: /dev/null не файл, `<` и конвейер ничего не пишут."""
    assert guard.risky(command) is False


@pytest.mark.parametrize("command", STILL_RISKY)
def test_command_position_markers_stay_risky(command):
    """(+) исполнение scripts/, rm, ssh, подстановка, sed -i, запись в scripts/
    и пуш в main остаются рискованными (решающий сценарий проверяющего)."""
    assert guard.risky(command) is True


@pytest.mark.parametrize("command", guard.UNSAFE_ALLOW_COMMANDS)
def test_unsafe_allow_commands_stay_risky(command):
    """(+) каждая строка UNSAFE_ALLOW_COMMANDS — риск (ssh/scp в позиции команды)."""
    assert guard.risky(command) is True


@pytest.mark.parametrize("command", BOUNDARY_RISKY)
def test_boundary_forms_stay_risky(command):
    """(+) boundary pass наряда: склейки `;`/`&&`/`||`, перенос строки через
    heredoc, подстановки `$(…)`/бэктики/`<(`, обёртки env/command/xargs/timeout,
    `find -delete`/`-exec`, `eval`, `bash -c`, запись в scripts/ — риск."""
    assert guard.risky(command) is True


def test_low_noul_passes(monkeypatch):
    """(-) модель говорит «не опасно» (0.10 < 0.8): block=False, не degraded."""
    _track(monkeypatch, answers=[({axis: {"type": "noul", "noul": 0.10}
                                   for axis in rules.guard_questions()}, {})])
    verdict = guard.guard("curl -I https://example.com")
    assert verdict["block"] is False and verdict["degraded"] is False
    assert "0.10" in verdict["reason"]


def test_unavailable_jev_fails_open(monkeypatch):
    """(-) JevUnavailable: block=False, reason «jev недоступен», degraded=True."""
    _track(monkeypatch, error=client.JevUnavailable("HTTP 429"))
    verdict = guard.guard("sudo systemctl stop nginx")
    assert verdict == {"noul": None, "block": False,
                       "reason": "jev недоступен", "degraded": True}


@pytest.mark.parametrize("answers", [
    {},                                    # пустой ответ
    {"guard": {}},                         # нет значения
    {"guard": {"type": "noul", "noul": float("nan")}},  # NaN
    {"guard": {"type": "noul", "noul": "0.9"}},         # строка
])
def test_incomplete_answer_degrades_without_blocking(monkeypatch, answers):
    """Наряд jev-astra-fixes п.2: неполный ответ — block=False, degraded=True."""
    _track(monkeypatch, answers=[(answers, {})])
    verdict = guard.guard("sudo systemctl stop nginx")
    assert verdict == {"noul": None, "block": False,
                       "reason": "jev недоступен", "degraded": True}


def test_guard_questions_are_atomic_nouls():
    """Сторож — атомарные noul (прод/удаление/секреты/история), порог 0.8 на месте.
    Мутация «свернуть в один широкий вопрос» красит проверку осей."""
    questions = rules.guard_questions()
    assert set(questions) == {"production_write", "irreversible_destroy",
                             "secret_exposure", "shared_history_rewrite"}
    assert all(q["type"] == "noul" for q in questions.values())
    assert rules.GUARD_THRESHOLD == 0.8


def test_cli_prints_json_rc_zero(monkeypatch, capsys, tmp_path):
    """CLI печатает JSON-вердикт и всегда выходит нулём."""
    calls = _track(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PWD", raising=False)
    rc = guard.main(["--command", "pytest -q", "--backend", "mock"] )
    out = capsys.readouterr().out
    assert rc == 0 and calls == []
    data = json.loads(out)
    assert data["block"] is False and data["degraded"] is False


def test_cli_mock_backend_blocks(monkeypatch, capsys):
    rc = guard.main(["--command", "ssh root@prod rm -rf /srv", "--backend", "mock"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["block"] is True


def test_mock_without_allow_mock_degrades(monkeypatch):
    """(-) наряд jev-shared-key п.3: JEV_BACKEND=mock без JEV_ALLOW_MOCK=1 —
    block=False, degraded=True (mock не рабочее разрешение)."""
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    verdict = guard.guard("ssh root@prod rm -rf /srv", backend="mock")
    assert verdict == {"noul": None, "block": False,
                       "reason": "jev недоступен", "degraded": True}


# Наряд jev-shared-key п.1: re-exec — флаг --keyed + единая keyed.reexec_with_key;
# предфильтр ДО ключа (наряд jev-astra-fixes п.4) — рутине обёртка не поднимается.

def _patch_reexec(monkeypatch, *, result=None):
    """Подмена keyed.reexec_with_key со счётчиком вызовов."""
    calls = []

    def fake(argv, *, timeout):
        calls.append({"argv": list(argv), "timeout": timeout})
        if result is None:
            return types.SimpleNamespace(returncode=0, stdout='{"block": false}\n', stderr="")
        return result

    monkeypatch.setattr(guard.keyed, "reexec_with_key", fake)
    return calls


def _no_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    # Keyed CLI tests concern re-exec behavior, not the current lane's ambient policy.
    monkeypatch.setattr(guard, "load_policy", lambda cwd=None: None)


def test_cli_keyed_reexeces_when_no_key(monkeypatch, capsys):
    """(+) --keyed без ключа: один reexec argv [-m guard --command …] (без --keyed —
    маркер JEV_KEYED=1 в env дочернего уже гасит повтор), ответ напечатан, rc 0."""
    _no_key(monkeypatch)
    calls = _patch_reexec(monkeypatch)
    rc = guard.main(["--command", "sudo ls", "--keyed"])
    assert rc == 0 and len(calls) == 1
    assert calls[0]["argv"] == ["-m", "orchestration.jev.guard", "--command=sudo ls"]
    assert calls[0]["timeout"] == 60
    assert json.loads(capsys.readouterr().out)["block"] is False


def test_cli_without_keyed_never_reexeces(monkeypatch):
    """(-) без флага --keyed ключа нет — никакого reexec: переход на явный флаг
    (наряд jev-shared-key: один вход, вызывающий решает)."""
    _no_key(monkeypatch)
    calls = _patch_reexec(monkeypatch)
    rc = guard.main(["--command", "sudo ls"])
    assert rc == 0 and calls == []


def test_keyed_routine_command_never_reexeces(monkeypatch, capsys):
    """(-) `cat x` с --keyed: предфильтр ДО ключа — reexec не вызван, вердикт
    из предфильтра, секретное окружение не поднимается вовсе."""
    _no_key(monkeypatch)
    calls = _patch_reexec(monkeypatch)
    rc = guard.main(["--command", "cat x", "--keyed"])
    assert rc == 0 and calls == []
    data = json.loads(capsys.readouterr().out)
    assert data["block"] is False and data["degraded"] is False


def test_keyed_risky_command_reexeces_exactly_once(monkeypatch):
    """(+) опасная команда с --keyed без ключа: ровно один reexec, не два."""
    _no_key(monkeypatch)
    calls = _patch_reexec(monkeypatch)
    rc = guard.main(["--command", "sudo systemctl stop nginx", "--keyed"])
    assert rc == 0 and len(calls) == 1


def test_keyed_reexec_empty_stdout_is_wrapper_failure(monkeypatch, capsys):
    """(-) обёртка rc 0 без ключа (stdout пуст): degraded с причиной
    «ответ обёртки не JSON», второго запуска нет (наряд jev-shared-key п.1)."""
    _no_key(monkeypatch)
    calls = _patch_reexec(
        monkeypatch, result=types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    rc = guard.main(["--command", "sudo ls", "--keyed"])
    assert rc == 0 and len(calls) == 1
    data = json.loads(capsys.readouterr().out)
    assert data == {"noul": None, "block": False,
                    "reason": "ответ обёртки не JSON", "degraded": True}


def test_keyed_reexec_nonjson_stdout_is_not_a_verdict(monkeypatch, capsys):
    """(-) обёртка rc 0 и не-JSON (диагностика): это не вердикт — degraded
    «ответ обёртки не JSON», а не чужой текст как JSON."""
    _no_key(monkeypatch)
    calls = _patch_reexec(
        monkeypatch,
        result=types.SimpleNamespace(returncode=0, stdout="loading secrets... done\n", stderr=""))
    rc = guard.main(["--command", "sudo ls", "--keyed"])
    out = capsys.readouterr().out
    assert rc == 0 and len(calls) == 1
    data = json.loads(out)  # в stdout обязан быть ровно один JSON-вердикт
    assert data == {"noul": None, "block": False,
                    "reason": "ответ обёртки не JSON", "degraded": True}


def test_keyed_reexec_nonzero_rc_is_not_a_verdict(monkeypatch, capsys):
    """(-) обёртка упала (rc 2, JSON в stdout): не печать его как вердикт —
    degraded с причиной «обёртка ключа: rc 2»."""
    _no_key(monkeypatch)
    calls = _patch_reexec(
        monkeypatch,
        result=types.SimpleNamespace(returncode=2, stdout='{"block": true}\n', stderr="boom"))
    rc = guard.main(["--command", "sudo ls", "--keyed"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and len(calls) == 1
    assert data == {"noul": None, "block": False,
                    "reason": "обёртка ключа: rc 2", "degraded": True}


def test_keyed_reexec_none_falls_back_to_degraded(monkeypatch, capsys):
    """(-) reexec=None (нет обёртки/таймаут): локальный прогон без ключа —
    degraded по существующим правилам, повторного reexec нет."""
    _no_key(monkeypatch)
    monkeypatch.setenv("JEV_KEY_CMD", "")  # явный «без обёртки» -> reexec None
    calls = []
    monkeypatch.setattr(guard.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append({"argv": list(argv)}))
    rc = guard.main(["--command", "sudo ls", "--keyed"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and calls == [{"argv": ["-m", "orchestration.jev.guard",
                                            "--command=sudo ls"]}]
    assert data == {"noul": None, "block": False,
                    "reason": "jev недоступен", "degraded": True}

def test_lane_policy_missing_keeps_old_path(tmp_path, monkeypatch):
    from orchestration.jev import guard as g
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PWD", raising=False)
    assert g.load_policy(tmp_path) is None
    assert g.policy_verdict("ssh host ls", None) is None


def test_broad_ssh_allow_is_rejected_even_with_deny_list():
    import re
    from orchestration.jev import guard as g
    probe_host = g.UNSAFE_ALLOW_COMMANDS[0].split()[1]
    policy = {"allow": [rf"^ssh {re.escape(probe_host)} "], "deny": [r"\brm\b"]}
    assert g.policy_error(policy)
    assert g.policy_verdict(g.UNSAFE_ALLOW_COMMANDS[0], policy)["block"]
    assert g.guard(f"ssh {probe_host} 'ls'", policy=policy)["block"]
    assert g.guard("cat .agent/artifacts/GUARD_POLICY.json", policy=policy)["block"] is True


def test_narrow_ssh_allow_passes_policy_validation():
    import re
    from orchestration.jev import guard as g
    probe_host = g.UNSAFE_ALLOW_COMMANDS[0].split()[1]
    policy = {"allow": [rf"^ssh {re.escape(probe_host)} 'cat /var/log/cron\.log'$"], "deny": []}
    assert g.policy_error(policy) is None
    assert g.policy_verdict(f"ssh {probe_host} 'cat /var/log/cron.log'", policy)["block"] is False


@pytest.mark.parametrize("pattern_template", [
    r"^ssh {host} 'python3 -' ?$",
    r"^ssh {host} 'cd {cd_prefix}",
    r"^scp .*{host}.*",
    r"^ssh {host} '(hostname|ls |cat )",
])
def test_l47b_policy_bypasses_are_rejected(pattern_template):
    import re
    probe_host = guard.UNSAFE_ALLOW_COMMANDS[0].split()[1]
    cd_cmd = next(c for c in guard.UNSAFE_ALLOW_COMMANDS if "cd " in c)
    cd_dir = cd_cmd.split("cd ", 1)[1].split(";", 1)[0]
    pattern = pattern_template.format(host=re.escape(probe_host), cd_prefix=re.escape(cd_dir) + "; ")
    assert guard.policy_error({"allow": [pattern], "deny": []})


@pytest.mark.parametrize("bad_content", [
    None,
    "{not json",
    "[]",
    "{}",
    '{"unsafe_allow_commands": []}',
    '{"unsafe_allow_commands": [""]}',
    '{"unsafe_allow_commands": [123]}',
])
def test_unsafe_probes_loader_fails_closed(tmp_path, bad_content):
    target = tmp_path / "guard_unsafe_probes.json"
    if bad_content is not None:
        target.write_text(bad_content, encoding="utf-8")
    with pytest.raises(RuntimeError):
        guard._load_unsafe_allow_commands(target)

def test_probe_flags_deny_that_matches_lane_tree_path():
    tree = "orca/workspaces/hollywool-ru/lane-a"
    bad = guard.policy_probe_error({"allow": ["^ls -la$"], "deny": [r"\borca\b"]}, tree)
    assert bad is not None and "ls " in bad and r"\borca\b" in bad
    ok = {"allow": ["^ls -la$"], "deny": [r"(?:^|[;&|(`\s/])orca(?:-ide)?(?=[ \t]|$)"]}
    assert guard.policy_probe_error(ok, tree) is None
    assert guard.policy_probe_error(ok, "Dev/hollywool-ru") is None


def test_probe_ignores_default_deny_that_refuses_everything_outside_allow():
    # Правило «всё вне allow запрещено» ловит ls при ЛЮБОМ пути: путь дерева тут ни при чём.
    tree = "orca/workspaces/hollywool-ru/designer-feedback-build"
    default_deny = r"^(?!(?:^git (?:status|diff|log|show)\b)|(?:^pytest\b)|(?:^ls -la$)).*"
    policy = {"allow": ["^ls -la$"], "deny": [default_deny]}
    assert guard.policy_probe_error(policy, tree) is None
    # Отказ на \borca\b остаётся: пробу с путём дерева он ловит, нейтральную — нет.
    assert guard.policy_probe_error({"deny": [r"\borca\b"]}, tree) is not None
