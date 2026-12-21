"""install/tests/test_register_hook.py — тесты обратимой регистрации хуков."""
import json
import subprocess
from pathlib import Path
from register_hook import codex_settings_path, merge, restore, settings_path


def test_multi_orchestrator_hooks_are_reversible(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "should-not-be-used"))
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    agy.parent.mkdir(parents=True)
    foreign = {"orca-status": {"keep": True}, "jev-route": [1]}
    agy.write_text(json.dumps(foreign))
    assert merge(tmp_path)["ok"]
    claude = json.loads(settings_path(tmp_path).read_text())["hooks"]["PreToolUse"]
    for name, matcher in (("deny-dangerous.sh", "Bash"), ("owner_question_gate.py", "AskUserQuestion|ExitPlanMode"), ("orchestrator_role_guard.py", "Write|Edit|MultiEdit|NotebookEdit")):
        assert any(name in h["command"] for g in claude if g.get("matcher") == matcher for h in g["hooks"])
    codex = codex_settings_path(tmp_path).read_text()
    for name in ("deny-dangerous.sh", "no_hidden_agents.py", "gh_watch_hint.py", "orchestrator_role_guard.py"):
        assert name in codex
    data = json.loads(agy.read_text())
    assert all(data[k] == v for k, v in foreign.items())
    assert len(data["hollywool-guards"]["SessionStart"]) == 1
    assert [g["matcher"] for g in data["hollywool-guards"]["PreToolUse"]] == ["run_command", "write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content", "ask_question"]
    assert merge(tmp_path)["already"]
    restore(tmp_path)
    assert json.loads(agy.read_text()) == foreign
    assert not (tmp_path / "should-not-be-used").exists()


def test_agy_commands_have_format_and_json_missing_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert merge(tmp_path)["ok"]
    groups = json.loads((tmp_path / ".gemini/config/hooks.json").read_text())["hollywool-guards"]
    for event, entries in groups.items():
        hooks = entries if event == "SessionStart" else [h for g in entries for h in g["hooks"]]
        for hook in hooks:
            command = hook["command"]
            assert "HW_HOOK_FORMAT=antigravity" in command
            from register_hook import hook_file_of
            command = command.replace(str(hook_file_of(command)), str(tmp_path / "missing-hook.py"))
            result = subprocess.run(command, shell=True, capture_output=True, text=True)
            assert result.returncode == 0
            assert json.loads(result.stdout) == ({"decision": "allow"} if event == "PreToolUse" else {})


def test_foreign_lookalike_survives_merge_and_restore(tmp_path):
    foreign = {"type": "command", "command": "python3 /foreign/my_no_hidden_agents.py"}
    for path, data in (
        (settings_path(tmp_path), {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [foreign]}]}}),
        (codex_settings_path(tmp_path), {"hooks": {"PreToolUse": [{"hooks": [foreign]}]}}),
        (tmp_path / ".gemini/config/hooks.json", {"hollywool-guards": {"PreToolUse": [{"matcher": "run_command", "hooks": [foreign]}]}}),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    assert merge(tmp_path)["ok"]
    for path in (settings_path(tmp_path), codex_settings_path(tmp_path), tmp_path / ".gemini/config/hooks.json"):
        assert foreign["command"] in path.read_text()
    assert restore(tmp_path)["ok"]
    for path in (settings_path(tmp_path), codex_settings_path(tmp_path), tmp_path / ".gemini/config/hooks.json"):
        assert foreign["command"] in path.read_text()


def test_corrupt_agy_prevents_partial_merge_and_restore_reports_error(tmp_path):
    assert merge(tmp_path)["ok"]
    claude, codex = settings_path(tmp_path), codex_settings_path(tmp_path)
    agy = tmp_path / ".gemini/config/hooks.json"
    claude.write_text('{}')
    codex.write_text('{}')
    agy.write_text("{")
    before = [path.read_bytes() for path in (claude, codex, agy)]
    assert not merge(tmp_path)["ok"]
    assert [path.read_bytes() for path in (claude, codex, agy)] == before
    report = restore(tmp_path)
    assert not report["ok"] and str(agy) in report["error"]


def test_agy_preserves_foreign_group_metadata_and_boundaries(tmp_path):
    agy = tmp_path / ".gemini/config/hooks.json"
    agy.parent.mkdir(parents=True)
    groups = [{"matcher": "run_command", "extra": n, "hooks": [{"command": f"python3 /foreign/{n}.py"}]} for n in (1, 2)]
    agy.write_text(json.dumps({"hollywool-guards": {"PreToolUse": groups}}))
    assert merge(tmp_path)["ok"]
    assert restore(tmp_path)["ok"]
    assert json.loads(agy.read_text())["hollywool-guards"]["PreToolUse"] == groups


def test_merge_rejects_invalid_agy_event_before_writes(tmp_path):
    agy = tmp_path / ".gemini/config/hooks.json"
    agy.parent.mkdir(parents=True)
    agy.write_text('{"hollywool-guards": {"PreToolUse": 42}}')
    result = merge(tmp_path)
    assert not result["ok"]
    assert not settings_path(tmp_path).exists() and not codex_settings_path(tmp_path).exists()


def test_restore_cleans_other_harnesses_when_claude_absent(tmp_path):
    assert merge(tmp_path)["ok"]
    settings_path(tmp_path).unlink()
    restore(tmp_path)
    assert "no_hidden_agents.py" not in codex_settings_path(tmp_path).read_text()
    assert "hollywool-guards" not in json.loads((tmp_path / ".gemini/config/hooks.json").read_text())


def test_codex_home_only_for_current_home(tmp_path, monkeypatch):
    current = tmp_path / "home"
    current.mkdir()
    monkeypatch.setenv("HOME", str(current))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-custom"))
    assert codex_settings_path(current) == tmp_path / "codex-custom" / "hooks.json"
    assert codex_settings_path(tmp_path / "other") == tmp_path / "other" / ".codex" / "hooks.json"
    assert merge(current)["ok"]
    assert codex_settings_path(current).exists()
    assert restore(current)["ok"]


def test_agy_stale_entry_is_replaced_and_backed_up(tmp_path):
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    agy.parent.mkdir(parents=True)
    original = {"orca-status": {"untouched": 1}, "hollywool-guards": {"PreToolUse": [{"hooks": [{"command": "/old/worker_lane_contract.py"}]}]}}
    agy.write_text(json.dumps(original))
    assert merge(tmp_path)["ok"]
    data = json.loads(agy.read_text())
    assert data["orca-status"] == original["orca-status"]
    assert "worker_lane_contract.py" not in json.dumps(data["hollywool-guards"])
    assert json.loads(next(agy.parent.glob("hooks.json.contour-bak-*")).read_text()) == original
    assert merge(tmp_path)["already"]


def test_missing_shell_hook_logs_without_blocking(tmp_path):
    import os
    import subprocess
    from register_hook import sh_hook_command
    result = subprocess.run(sh_hook_command(tmp_path / "missing.sh", "antigravity"), shell=True,
                            env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert result.returncode == 0
    assert "missing.sh" in (tmp_path / ".cache/hollywool-hooks/missing.log").read_text()


def test_register_hook_both_events_clean(tmp_path):
    rep = merge(tmp_path)
    assert rep["ok"] is True
    assert rep["already"] is False

    sp = settings_path(tmp_path)
    assert sp.exists()
    data = json.loads(sp.read_text(encoding="utf-8"))
    hooks = data.get("hooks", {})

    assert "InstructionsLoaded" in hooks
    assert "PreToolUse" in hooks
    bash_groups = [g for g in hooks["PreToolUse"] if g.get("matcher") == "Bash"]
    assert len(bash_groups) == 1
    assert any("noise_rewrite.py" in h["command"] for h in bash_groups[0]["hooks"])
    # Наряд hook-reg: сторож запуска агентов регистрируется вместе с остальными.
    assert any("no_hidden_agents.py" in h["command"] for h in bash_groups[0]["hooks"])
    assert any("no_named_subagents.py" in h["command"] for g in hooks["PreToolUse"] if g.get("matcher") == "Agent" for h in g["hooks"])
    for retired in ("relay_kill_guard.py", "lane_thread_guard.py", "coordinator_card_after_compact.py"):
        assert retired not in json.dumps(hooks)


def test_register_hook_adds_guard_to_existing_bash_group(tmp_path):
    """Живой апгрейд: settings.json уже несёт Bash-группу (deny-dangerous и др.)
    — сторож докладывается в неё, не создаёт вторую группу и не трогает чужое."""
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    foreign = {"type": "command", "command": "$HOME/.agents/hooks/deny-dangerous.sh", "timeout": 5}
    sp.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [foreign]}
    ]}}), encoding="utf-8")

    rep = merge(tmp_path)
    assert rep["ok"] is True
    data = json.loads(sp.read_text(encoding="utf-8"))
    bash_groups = [g for g in data["hooks"]["PreToolUse"] if g.get("matcher") == "Bash"]
    assert len(bash_groups) == 1
    commands = [h["command"] for h in bash_groups[0]["hooks"]]
    assert any("deny-dangerous" in c for c in commands), "чужой хук сохранён"
    assert any("no_hidden_agents.py" in c for c in commands)
    assert any("noise_rewrite.py" in c for c in commands)
    assert len(commands) == len(set(commands)), "дубликатов нет"


def test_register_hook_idempotent(tmp_path):
    merge(tmp_path)
    rep2 = merge(tmp_path)
    assert rep2["ok"] is True
    assert rep2["already"] is True
    assert rep2["backup"] is None


def test_register_hook_restore_clean(tmp_path):
    merge(tmp_path)
    rep_res = restore(tmp_path)
    assert rep_res["ok"] is True
    assert rep_res["removed"] is True

    sp = settings_path(tmp_path)
    data = json.loads(sp.read_text(encoding="utf-8"))
    hooks = data.get("hooks", {})
    assert "InstructionsLoaded" not in hooks
    assert "PreToolUse" not in hooks


def test_register_hook_backup_created_only_on_change(tmp_path):
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({"permissions": {}}), encoding="utf-8")

    rep1 = merge(tmp_path)
    assert rep1["backup"] is not None
    assert Path(rep1["backup"]).exists()

    rep2 = merge(tmp_path)
    assert rep2["backup"] is None
    backups = list(sp.parent.glob("settings.json.contour-bak-*"))
    assert len(backups) == 1


# --- Наряд unit1_common_guard: тот же сторож в канал Codex ----------------------


def test_register_hook_codex_guard_preserves_foreign_and_is_idempotent(tmp_path):
    """Codex читает тот же формат: сторож докладывается в существующую группу
    PreToolUse, чужой хук сохранён, повтор ничего не меняет."""
    cp = codex_settings_path(tmp_path)
    cp.parent.mkdir(parents=True, exist_ok=True)
    foreign = {"type": "command", "command": "/usr/local/bin/orca-hook.sh", "timeout": 5}
    cp.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [foreign]},
        {"hooks": [{"type": "command", "command": "python3 /other.py", "timeout": 5}]},
    ]}}), encoding="utf-8")

    rep = merge(tmp_path)
    assert rep["ok"] is True and rep["already"] is False
    data = json.loads(cp.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    commands = [h["command"] for g in groups for h in g["hooks"]]
    assert any("orca-hook.sh" in c for c in commands), "чужой хук сохранён"
    assert any("/other.py" in c for c in commands), "вторая чужая группа сохранена"
    guards = [c for c in commands if "no_hidden_agents.py" in c]
    assert len(guards) == 1, "сторож ровно одной записью"

    rep2 = merge(tmp_path)
    assert rep2["already"] is True and rep2["backup"] is None
    commands2 = [h["command"] for g in json.loads(cp.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
                 for h in g["hooks"]]
    assert len([c for c in commands2 if "no_hidden_agents.py" in c]) == 1


def test_register_hook_codex_is_created_without_matcher(tmp_path):
    """Пустой ~/.codex/hooks.json: создаётся группа PreToolUse без matcher —
    Codex-группы matcher не несут, чужого ключа не выдумываем."""
    assert merge(tmp_path)["ok"] is True
    groups = json.loads(codex_settings_path(tmp_path).read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(groups) == 1 and "matcher" not in groups[0]
    assert "no_hidden_agents.py" in groups[0]["hooks"][0]["command"]


def test_register_hook_restore_removes_codex_guard(tmp_path):
    cp = codex_settings_path(tmp_path)
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": "python3 /keep.py", "timeout": 5}]},
    ]}}), encoding="utf-8")
    merge(tmp_path)
    restore(tmp_path)
    commands = [h["command"] for g in json.loads(cp.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
                for h in g["hooks"]]
    assert not any("no_hidden_agents.py" in c for c in commands)
    assert any("/keep.py" in c for c in commands), "чужой хук restore не снимает"


# --- Наряд unit 4: устаревший путь хука чинится на этот чекаут ------------------


def test_register_hook_repoints_stale_claude_guard_to_this_checkout(tmp_path):
    """Запись сторожа с путём в другой чекаут обновляется; живая машина несла
    ровно такой путь (основной чекаут вместо исполняющей копии)."""
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    stale = "/other/checkout/hooks/no_hidden_agents.py"
    foreign = {"type": "command", "command": "$HOME/.agents/hooks/deny-dangerous.sh", "timeout": 5}
    sp.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [foreign,
                                      {"type": "command", "command": f"python3 {stale}", "timeout": 5}]}
    ]}}), encoding="utf-8")

    rep = merge(tmp_path)
    assert rep["ok"] is True and rep["already"] is False
    data = json.loads(sp.read_text(encoding="utf-8"))
    commands = [h["command"] for g in data["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert not any(stale in c for c in commands), "устаревший путь убран"
    guards = [c for c in commands if "no_hidden_agents.py" in c]
    assert len(guards) == 1 and guards[0] != f"python3 {stale}"
    assert any("deny-dangerous" in c for c in commands), "чужой хук сохранён"

    rep2 = merge(tmp_path)
    assert rep2["already"] is True and rep2["backup"] is None, "повтор идемпотентен"


def test_register_hook_repoints_stale_codex_guard_to_this_checkout(tmp_path):
    cp = codex_settings_path(tmp_path)
    cp.parent.mkdir(parents=True, exist_ok=True)
    stale = 'python3 "/other/checkout/hooks/no_hidden_agents.py"'
    cp.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": stale, "timeout": 5}]},
    ]}}), encoding="utf-8")

    rep = merge(tmp_path)
    assert rep["ok"] is True and rep["already"] is False
    data = json.loads(cp.read_text(encoding="utf-8"))
    commands = [h["command"] for g in data["hooks"]["PreToolUse"] for h in g["hooks"]]
    guards = [c for c in commands if "no_hidden_agents.py" in c]
    assert len(guards) == 1 and guards[0] != stale

    rep2 = merge(tmp_path)
    assert rep2["already"] is True and rep2["backup"] is None


def test_gh_watch_hint_is_installed_once_and_in_template(tmp_path):
    merge(tmp_path)
    merge(tmp_path)
    data = json.loads(settings_path(tmp_path).read_text(encoding="utf-8"))
    commands = [h["command"] for g in data["hooks"]["PreToolUse"]
                if g.get("matcher") == "Bash" for h in g["hooks"]
                if "gh_watch_hint.py" in h["command"]]
    assert len(commands) == 1
    template = json.loads((Path(__file__).resolve().parents[2] / "templates/settings.hooks.json").read_text())
    assert any("gh_watch_hint.py" in h["command"]
               for g in template["hooks"]["PreToolUse"] if g.get("matcher") == "Bash"
               for h in g["hooks"])
    restore(tmp_path)
    assert "gh_watch_hint.py" not in settings_path(tmp_path).read_text()


def test_expected_entries_contain_no_named_subagents_pretooluse_agent():
    from register_hook import HOOK_NO_NAMED, get_expected_entries
    found = [(e, b) for e, b in get_expected_entries()
             if e == "PreToolUse" and b.get("matcher") == "Agent"
             and any(HOOK_NO_NAMED.name in h["command"] for h in b["hooks"])]
    assert len(found) == 1


def test_register_hook_registers_no_named_subagents_once_and_restores(tmp_path):
    merge(tmp_path)
    merge(tmp_path)
    data = json.loads(settings_path(tmp_path).read_text(encoding="utf-8"))
    cmds = [h["command"] for g in data["hooks"]["PreToolUse"] if g.get("matcher") == "Agent"
            for h in g["hooks"] if "no_named_subagents.py" in h["command"]]
    assert len(cmds) == 1
    restore(tmp_path)
    data = json.loads(settings_path(tmp_path).read_text(encoding="utf-8")) if settings_path(tmp_path).exists() else {}
    assert "no_named_subagents.py" not in json.dumps(data)


def test_register_hook_removes_retired_lane_hooks_from_claude_and_codex(tmp_path):
    """Полосы сняты 28.10: переустановка убирает записи снятых хуков, чужие записи остаются."""
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    foreign = {"type": "command", "command": "$HOME/.agents/hooks/deny-dangerous.sh", "timeout": 5}
    lane = {"type": "command", "command": "python3 $HOME/.agents/hooks/worker_lane_contract.py"}
    lookalike = {"type": "command", "command": "python3 /custom/check_worker_lane_contract.py"}
    relay = {"type": "command", "command": 'python3 "/x/hooks/relay_kill_guard.py"', "timeout": 5}
    card = {"type": "command", "command": 'python3 "/x/hooks/coordinator_card_after_compact.py"', "timeout": 5}
    sp.write_text(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [foreign, lane, relay, lookalike]}],
        "SessionStart": [{"matcher": "compact", "hooks": [card]}],
    }}), encoding="utf-8")
    codex = tmp_path / ".codex" / "hooks.json"
    codex.parent.mkdir(parents=True, exist_ok=True)
    codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [foreign, lane, lookalike]}]}}), encoding="utf-8")

    rep = merge(tmp_path)
    assert rep["ok"] is True

    for path in (sp, codex):
        text = path.read_text(encoding="utf-8")
        for retired in ("hooks/worker_lane_contract", "relay_kill_guard", "coordinator_card_after_compact"):
            assert retired not in text, (path, retired)
        assert "/custom/check_worker_lane_contract.py" in text, path  # чужая запись с похожим именем цела
        assert "deny-dangerous.sh" in text
    assert "SessionStart" not in json.loads(sp.read_text(encoding="utf-8"))["hooks"]
    assert merge(tmp_path)["already"] is True


def test_cron_guard_registered_once_idempotent_and_restored(tmp_path):
    """Сторож разового CronCreate: PreToolUse с matcher CronCreate, только Claude."""
    merge(tmp_path)
    data = json.loads(settings_path(tmp_path).read_text(encoding="utf-8"))
    groups = [g for g in data["hooks"]["PreToolUse"] if g.get("matcher") == "CronCreate"]
    assert len(groups) == 1, "группа CronCreate одна"
    assert len(groups[0]["hooks"]) == 1, "запись хука одна"
    entry = groups[0]["hooks"][0]
    assert entry["timeout"] == 5
    assert "session_cron_guard.py" in entry["command"]
    # у Codex и AGY инструмента CronCreate нет - записи быть не должно
    assert "session_cron_guard" not in codex_settings_path(tmp_path).read_text(encoding="utf-8")
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    assert "session_cron_guard" not in agy.read_text(encoding="utf-8")
    # повторная регистрация ничего не меняет
    before = settings_path(tmp_path).read_text(encoding="utf-8")
    assert merge(tmp_path)["already"] is True
    assert settings_path(tmp_path).read_text(encoding="utf-8") == before
    assert len([g for g in json.loads(before)["hooks"]["PreToolUse"]
                if g.get("matcher") == "CronCreate" for h in g["hooks"]
                if "session_cron_guard.py" in h["command"]]) == 1
    # restore убирает запись
    restore(tmp_path)
    assert "session_cron_guard" not in settings_path(tmp_path).read_text(encoding="utf-8")


def test_background_exit_guard_registered_once_for_claude_only(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert merge(tmp_path)["ok"]
    name = "background_exit_guard.py"
    groups = json.loads(settings_path(tmp_path).read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert [(g.get("matcher"), h["timeout"]) for g in groups for h in g["hooks"]
            if name in h["command"]] == [("Bash", 5)]
    assert name not in codex_settings_path(tmp_path).read_text(encoding="utf-8")
    assert name not in (tmp_path / ".gemini/config/hooks.json").read_text(encoding="utf-8")
    assert merge(tmp_path)["already"] is True
    restore(tmp_path)
    assert name not in settings_path(tmp_path).read_text(encoding="utf-8")
