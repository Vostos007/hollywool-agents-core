"""guard --policy-only: вердикт одной политики полосы, без модели и ключа.

Наряд l138-pi-guard-policy: deny-правила GUARD_POLICY.json не блокировали
команды в pi — жёсткий сторож полосу не читает, а советник зовётся уже ПОСЛЕ
выключателя JEV_PI=off (локальный запуск полосы ставит его всегда). Для
pi_jev.ts сторож получил флаг `--policy-only`: вердикт только из политики,
до модели и ключа; молчание политики — block=false, reason про молчание.

Мутационный гейт (G3 наряда): убери ранний return для --policy-only в
orchestration/jev/guard.py — эти тесты обязаны покраснеть (модель/ключ
внезапно нужны, у молчания пропадает честный ответ).
"""
import hashlib
import json

from orchestration.jev import client, guard

# Deny/allow из наряда l138 (сокращены до проверяемых правил).
LANE_POLICY = {
    "allow": ["^git (status|diff|log)\\b", "^ls\\b"],
    "deny": ["\\bgh pr merge\\b", "--admin\\b", "git worktree (remove|prune)\\b"],
}


def _policy_dir(tmp_path, policy=None, *, stamp: str | None = None):
    """Каталог дерева; с политикой — пишет GUARD_POLICY.json. Сторож файл не читает
    (подъёма полосы больше нет, доверять файлу нечем), тест подставляет политику сам."""
    if policy is not None:
        base = tmp_path / ".agent" / "artifacts"
        base.mkdir(parents=True)
        (base / "GUARD_POLICY.json").write_text(json.dumps(policy), encoding="utf-8")
    return tmp_path


def _run(tmp_path, command, capsys, monkeypatch, extra=()):
    # --policy-only не имеет права ни звать модель, ни перезапускаться под ключом:
    # обе подмены стреляют AssertionError, если ранний return выпал (гейт G3).
    def no_model(*args, **kwargs):
        raise AssertionError("модель при --policy-only не зовётся")

    def no_reexec(*args, **kwargs):
        raise AssertionError("перезапуск под ключом при --policy-only не нужен")

    monkeypatch.setattr(client, "backend_ask", no_model)
    monkeypatch.setattr(guard.keyed, "reexec_with_key", no_reexec)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PWD", raising=False)
    policy_path = tmp_path / ".agent" / "artifacts" / "GUARD_POLICY.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else None
    monkeypatch.setattr(guard, "load_policy", lambda cwd=None: policy)
    rc = guard.main(["--command", command, "--policy-only", *extra,
                     "--cwd", str(tmp_path)])
    return rc, json.loads(capsys.readouterr().out)


def test_silent_policy_is_block_false_with_visible_reason(tmp_path, capsys, monkeypatch):
    """(+) GUARD_POLICY.json нет: block=false, reason про молчание политики
    (проба координатора: `ls -la` без политики — раньше вердикта не было вовсе)."""
    rc, verdict = _run(_policy_dir(tmp_path), "ls -la", capsys, monkeypatch)
    assert rc == 0
    assert verdict["noul"] == 0.0
    assert verdict["block"] is False
    assert "молчит" in verdict["reason"]
    assert verdict["degraded"] is False


def test_lane_deny_blocks_gh_pr_merge_with_admin(tmp_path, capsys, monkeypatch):
    """(+) deny-правило наряда ловит `gh pr merge 1 --squash --admin`."""
    rc, verdict = _run(_policy_dir(tmp_path, LANE_POLICY),
                       "gh pr merge 1 --squash --admin", capsys, monkeypatch)
    assert rc == 0
    assert verdict["block"] is True
    assert "запрещено" in verdict["reason"]


def test_lane_deny_blocks_worktree_remove_force(tmp_path, capsys, monkeypatch):
    """(+) deny-правило наряда ловит `git worktree remove /x --force`."""
    rc, verdict = _run(_policy_dir(tmp_path, LANE_POLICY),
                       "git worktree remove /x --force", capsys, monkeypatch)
    assert rc == 0
    assert verdict["block"] is True


def test_risky_command_with_silent_policy_answers_without_model_or_key(
        tmp_path, capsys, monkeypatch):
    """(+) рискованная команда при молчащей политике: --policy-only отвечает сам
    (block=false), ни модели, ни перезапуска под ключом (флаг --keyed не спасает
    ранний return политики — он раньше keyed-ветки)."""
    rc, verdict = _run(_policy_dir(tmp_path), "ssh host ls", capsys, monkeypatch,
                       extra=("--keyed",))
    assert rc == 0
    assert verdict["block"] is False
    assert "молчит" in verdict["reason"]


# ---- Наряд l139-pi-guard-holes: битая политика и отпечаток ------------------


def test_policy_with_uncompilable_regex_is_invalid_and_blocks(tmp_path, capsys, monkeypatch):
    """(-) п.3 наряда l139: политика JSON, но regex не компилируется — invalid, блок."""
    _policy_dir(tmp_path, {"allow": ["(unclosed"], "deny": []})
    rc, verdict = _run(tmp_path, "ls -la", capsys, monkeypatch)
    assert rc == 0
    assert verdict["block"] is True and verdict["invalid"] is True
    assert "не компилируется" in verdict["reason"]


def test_policy_without_allow_or_deny_keys_is_invalid_and_blocks(
        tmp_path, capsys, monkeypatch):
    """(-) п.3 наряда l139: в политике нет ключей allow/deny — invalid, блок."""
    _policy_dir(tmp_path, {"only": "чужой ключ"})
    rc, verdict = _run(tmp_path, "ls -la", capsys, monkeypatch)
    assert rc == 0
    assert verdict["block"] is True and verdict["invalid"] is True


def test_guard_never_reads_policy_file_from_tree(tmp_path, monkeypatch):
    """Файл политики в дереве не доверенный: подъёма полосы нет, сверить отпечаток
    нечем, поэтому load_policy политику из файла не отдаёт."""
    _policy_dir(tmp_path, LANE_POLICY)
    monkeypatch.chdir(tmp_path)
    assert guard.load_policy(tmp_path) is None
