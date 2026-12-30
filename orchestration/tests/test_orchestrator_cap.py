"""Historical capacity diagnostics only. Since 2026-12-30 horcachat always
requests a fresh chat. The original contract below describes the former policy.

Потолок оркестраторов на репозиторий (решение владельца 11.12.2026, круг 5).

Правило: в одном git common dir (все его worktree вместе) открыто не больше
одного оркестратора каждого семейства (claude, codex, antigravity). Круг 5:
правило применяется ТОЛЬКО в эстафете horcachat — модуль
tools/hw-run/wrap/orchestrator_cap.py больше не разбирает команды оболочки
(разбор в хуке вёл в бесконечные круги ревью и убран вместе с хуком).

Здесь проверяются сами функции: find_orca_cli (hw_peers._find_orca_cli,
затем which orca-ide), read_snapshot (одно чтение agent list),
open_sessions (подсчёт занятых: working всегда, done в окне 7200 с — ровно
7200 с занимает, 7200 с + 1 мс уже нет; записи без orcaSessionId
считаются; folder: через orca worktree show; ошибка одной записи — пропуск
только её; truncated без совпадения — предупреждение; круг 6: бюджет
исчерпан после найденного совпадения — busy с неполным списком, а не
unknown; cli/snapshot передаются параметром) и cap_decision (свободно |
занято(адресаты, только_я; при неполном списке только_я не утверждается) |
неизвестно(причина)).
Список сессий и worktree show подменяются фейковым CLI (ORCA_CLI_COMMAND),
репозитории — настоящие временные git-репо, чтобы git common dir считался
тем же кодом, что и в бою.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "hw-run" / "wrap"))
sys.path.insert(0, str(ROOT / "tools" / "hw-peers"))

import hw_peers
import orchestrator_cap


def _agent(session_id: str, agent_id: str, state: str, worktree: str,
           updated: object = None, kind: str = "chat") -> dict:
    return {
        "hostId": "local",
        "kind": kind,
        "orcaSessionId": session_id,
        "agent": agent_id,
        "state": state,
        "worktreeId": f"{session_id}::{worktree}",
        "updatedAt": time.time() * 1000.0 if updated is None else updated,
    }


@pytest.fixture
def repos(tmp_path):
    """(repo, worktree, other_repo): настоящие git-репозитории во временном каталоге."""
    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    repo = tmp_path / "repoA"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "x")
    worktree = tmp_path / "repoA-wt"
    git(repo, "worktree", "add", "-q", str(worktree), "-b", "side")
    other = tmp_path / "repoB"
    other.mkdir()
    git(other, "init", "-q")
    git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "x")
    return repo, worktree, other


@pytest.fixture
def fake_orca(tmp_path, monkeypatch):
    """CLI-скрипт: `agent list --json` — список из FAKE_ORCA_AGENTS,
    `worktree show --worktree <sel> --json` — карта FAKE_ORCA_WORKTREES
    (нет селектора — ok:false, как настоящая Orca)."""
    data = tmp_path / "orca-agents.json"
    script = tmp_path / "orca-cli"
    script.write_text(dedent("""\
        #!/usr/bin/env python3
        import json, os, sys
        if sys.argv[1:3] == ["agent", "list"]:
            print(open(os.environ["FAKE_ORCA_AGENTS"]).read(), end="")
        elif sys.argv[1:3] == ["worktree", "show"]:
            selector = sys.argv[sys.argv.index("--worktree") + 1]
            paths = json.loads(os.environ.get("FAKE_ORCA_WORKTREES") or "{}")
            if selector in paths:
                print(json.dumps({"ok": True, "result": {"worktree": {"path": paths[selector]}}}))
            else:
                print(json.dumps({"ok": False, "error": {"code": "selector_not_found"}}))
        """))
    script.chmod(0o755)
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(script))
    monkeypatch.setenv("FAKE_ORCA_AGENTS", str(data))
    monkeypatch.setenv("FAKE_ORCA_WORKTREES", "{}")

    def set_agents(agents: list, truncated: bool = False) -> None:
        data.write_text(json.dumps(
            {"result": {"agents": list(agents), "truncated": truncated}}))

    def set_worktrees(paths: dict) -> None:
        monkeypatch.setenv("FAKE_ORCA_WORKTREES", json.dumps(paths))

    set_agents.set_worktrees = set_worktrees
    return set_agents


@pytest.fixture(autouse=True)
def _no_ambient_orca_session(monkeypatch):
    """Изоляция от машины: решение и «только я» зависят от собственного orca id
    сессии. Каждый тест задаёт его явно или получает чистое «нет своего id»."""
    monkeypatch.delenv("ORCA_SESSION_ID", raising=False)
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID", raising=False)


# --- find_orca_cli -------------------------------------------------------------

def test_find_orca_cli_which_orca_ide(tmp_path, monkeypatch):
    """hw_peers._find_orca_cli ничего не нашёл — ищем which по именам orca,
    orca-ide, orca-dev: на хосте CLI установлен как /usr/bin/orca-ide, без
    этого шага потолок молча выключен."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORCA_CLI_COMMAND", raising=False)
    monkeypatch.setattr(hw_peers, "_find_orca_cli", lambda: "")
    fake = tmp_path / "bin" / "orca-ide"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setattr(orchestrator_cap.shutil, "which",
                        lambda name: str(fake) if name == "orca-ide" else None)
    assert orchestrator_cap.find_orca_cli() == str(fake)
    # ничего не нашлось — пусто: Orca недоступна
    monkeypatch.setattr(orchestrator_cap.shutil, "which", lambda name: None)
    assert orchestrator_cap.find_orca_cli() == ""


def test_find_orca_cli_prefers_hw_peers_findings(tmp_path, monkeypatch):
    """Сначала то, что находит hw_peers._find_orca_cli (домашние пути главнее
    which), затем собственный which по порядку имён."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORCA_CLI_COMMAND", raising=False)
    local = tmp_path / ".config" / "orca" / "cli" / "bin" / "orca"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\n")
    local.chmod(0o755)
    fake = tmp_path / "orca-elsewhere"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setattr(orchestrator_cap.shutil, "which", lambda name: str(fake))
    assert orchestrator_cap.find_orca_cli() == str(local)


# --- open_sessions: подсчёт ----------------------------------------------------

def test_counts_working_of_family_in_same_common_dir(repos, fake_orca):
    repo, worktree, other = repos
    fake_orca([
        _agent("s1", "codex", "working", str(worktree)),  # соседний worktree того же репо
        _agent("s2", "claude", "working", str(repo)),     # другое семейство
        _agent("s3", "codex", "working", str(other)),     # другой git common dir
        _agent("s4", "codex", "done", str(repo),
               updated=time.time() * 1000.0 - 8000 * 1000.0),  # старая done
        _agent("s5", "codex", "idle", str(repo)),         # не working и не done
        {"hostId": "remote", "orcaSessionId": "s6", "agent": "codex",
         "state": "working", "worktreeId": "s6::" + str(repo),
         "updatedAt": time.time() * 1000.0},              # не локальный хост
    ])
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert warning is None
    assert [record["orca_id"] for record in records] == ["s1"]
    assert records[0]["state"] == "working" and records[0]["kind"] == "chat"


def test_inherited_git_dir_does_not_hide_busy_session(repos, fake_orca, monkeypatch):
    # обе стороны сравнения — без унаследованных GIT_*: иначе кандидат читался как чужой репо
    repo, worktree, other = repos
    fake_orca([_agent("s1", "codex", "working", str(worktree))])
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert warning is None and [record["orca_id"] for record in records] == ["s1"]


def test_unparsable_git_answer_is_unknown_not_free(repos, fake_orca, monkeypatch):
    repo, worktree, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(worktree))])
    real_run = subprocess.run

    def nul(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            return subprocess.CompletedProcess(args, 0, b"/srv/x\x00y\n", b"")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", nul)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"


def test_fresh_done_occupies_stale_does_not(repos, fake_orca):
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "done", str(repo),
                      updated=time.time() * 1000.0 - 1000.0)])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s1"]
    fake_orca([_agent("s1", "codex", "done", str(repo),
                      updated=time.time() * 1000.0 - 8000 * 1000.0)])
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert records == [] and warning is None


def test_ttl_boundary_exactly_7200s_and_plus_1ms(repos, fake_orca, monkeypatch):
    """TTL ровно 7200 с — done ещё занимает место; 7200 с + 1 мс — уже нет.
    Время зафиксировано, чтобы граница не зависела от скорости прогона."""
    repo, _, _ = repos
    frozen = time.time() * 1000.0
    monkeypatch.setattr(orchestrator_cap, "_now_ms", lambda: frozen)
    fake_orca([_agent("s0", "codex", "done", str(repo),
                      updated=frozen - 7200 * 1000.0)])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s0"]
    fake_orca([_agent("s0", "codex", "done", str(repo),
                      updated=frozen - 7200 * 1000.0 - 1.0)])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert records == []


def test_working_busy_regardless_of_age(repos, fake_orca):
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo),
                      updated=time.time() * 1000.0 - 86400 * 1000.0)])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s1"]


def test_record_without_session_id_counts(repos, fake_orca):
    """Запись без orcaSessionId (но с семейством и путём) занимает место —
    адреса для передачи нет (orca_id == "")."""
    repo, _, _ = repos
    fake_orca([_agent("", "codex", "working", str(repo)),
               _agent("s2", "codex", "done", str(repo),
                      updated=time.time() * 1000.0 - 1000.0)])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["", "s2"]


def test_broken_record_before_valid_working_is_skipped_alone(repos, fake_orca):
    """Битые записи (любое исключение, не-словарь, мусорный/отсутствующий
    updatedAt) перед валидной working пропускаются по одной — валидная
    считается."""
    repo, _, _ = repos
    fake_orca([
        "не словарь",
        {"orcaSessionId": "sX", "agent": "codex", "state": "working",
         "worktreeId": "sX::" + str(repo)},  # нет updatedAt
        _agent("sN", "codex", "working", str(repo), updated="NaN"),
        {"orcaSessionId": "sR", "agent": "codex", "state": "working",
         "worktreeId": "sR::" + str(repo), "updatedAt": {"oops": 1}},  # float() бросает
        _agent("s2", "codex", "working", str(repo)),
    ])
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert warning is None
    assert [record["orca_id"] for record in records] == ["s2"]


def test_folder_worktreeid_resolved_via_orca(repos, fake_orca):
    """worktreeId folder:<id> — путь через orca worktree show; не разрешился —
    запись пропускается (fail-open, но предупреждения нет: это одна запись)."""
    repo, _, _ = repos
    fake_orca([{"hostId": "local", "kind": "chat", "orcaSessionId": "s1",
                "agent": "codex", "state": "working", "worktreeId": "folder:f1",
                "updatedAt": time.time() * 1000.0}])
    fake_orca.set_worktrees({"folder:f1": str(repo)})
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s1"]
    fake_orca.set_worktrees({})
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert records == [] and warning is None


def test_truncated_without_match_warns(repos, fake_orca):
    """truncated:true без совпадений — предупреждение (пустому списку верить
    нельзя); с совпадением — занятость надёжна, предупреждение остаётся."""
    repo, _, _ = repos
    fake_orca([], truncated=True)
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert records == [] and warning is not None
    fake_orca([_agent("s1", "codex", "working", str(repo))], truncated=True)
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s1"]
    assert warning == "orca_snapshot_truncated"  # круг 7: «только я» не утверждается


def test_open_sessions_uses_passed_snapshot_without_refetching(repos, fake_orca):
    """Круг 6: снимок agent list передаётся в open_sessions/cap_decision —
    список не читается заново (между снимком и вызовом список изменился:
    считан именно снимок, а не живой список)."""
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo))])
    snapshot = json.loads(Path(os.environ["FAKE_ORCA_AGENTS"]).read_text(encoding="utf-8"))
    fake_orca([_agent("s2", "codex", "working", str(repo))])  # живой список уже другой
    records, warning = orchestrator_cap.open_sessions("codex", str(repo), snapshot=snapshot)
    assert [record["orca_id"] for record in records] == ["s1"] and warning is None
    decision = orchestrator_cap.cap_decision("codex", str(repo), "", snapshot=snapshot)
    assert [record["orca_id"] for record in decision["recipients"]] == ["s1"]


def test_read_snapshot_feeds_open_sessions_once(repos, fake_orca, monkeypatch):
    """Круг 6: read_snapshot — одно чтение agent list (снимок для потолка и
    preflight адресатов); truncated из снимка учитывается; пустой cli —
    прежний поиск find_orca_cli."""
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo))], truncated=True)
    snapshot = orchestrator_cap.read_snapshot()
    records, warning = orchestrator_cap.open_sessions("codex", str(repo), snapshot=snapshot)
    assert [record["orca_id"] for record in records] == ["s1"]
    assert warning == "orca_snapshot_truncated"  # занятость надёжна, список неполный
    fake_orca([], truncated=True)
    snapshot = orchestrator_cap.read_snapshot()
    records, warning = orchestrator_cap.open_sessions("codex", str(repo), snapshot=snapshot)
    assert records == [] and warning == "orca_snapshot_truncated"
    monkeypatch.setattr(orchestrator_cap, "find_orca_cli", lambda: "")
    with pytest.raises(orchestrator_cap.CapError, match="orca_cli_unavailable"):
        orchestrator_cap.read_snapshot()


def test_ordering_working_first_then_freshest_done(repos, fake_orca):
    repo, _, _ = repos
    now = time.time() * 1000.0
    fake_orca([
        _agent("done-old", "codex", "done", str(repo), updated=now - 2000.0),
        _agent("s-work", "codex", "working", str(repo)),
        _agent("done-new", "codex", "done", str(repo), updated=now - 1000.0),
    ])
    records, _ = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s-work", "done-new", "done-old"]


def test_open_sessions_errors_raise_cap_error(repos, tmp_path, monkeypatch, fake_orca):
    repo, _, _ = repos
    fake_orca([])
    # не репозиторий: git common dir не определён
    with pytest.raises(orchestrator_cap.CapError, match="no_common_dir"):
        orchestrator_cap.open_sessions("codex", str(tmp_path / "not-a-repo"))
    # нет CLI: Orca недоступна
    monkeypatch.delenv("ORCA_CLI_COMMAND", raising=False)
    monkeypatch.setattr(hw_peers, "_find_orca_cli", lambda: "")
    monkeypatch.setattr(orchestrator_cap.shutil, "which", lambda name: None)
    with pytest.raises(orchestrator_cap.CapError, match="orca_cli_unavailable"):
        orchestrator_cap.open_sessions("codex", str(repo))


def test_open_sessions_and_cap_decision_accept_cli_param(repos, fake_orca, monkeypatch):
    """Круг 6: horcachat передаёт выбранный CLI параметром (cli=); пустой cli —
    прежний поиск find_orca_cli."""
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo))])
    monkeypatch.setattr(orchestrator_cap, "find_orca_cli", lambda: "")  # «поиск» ничего не находит
    cli = os.environ["ORCA_CLI_COMMAND"]
    records, _ = orchestrator_cap.open_sessions("codex", str(repo), cli=cli)
    assert [record["orca_id"] for record in records] == ["s1"]
    decision = orchestrator_cap.cap_decision("codex", str(repo), "", cli=cli)
    assert decision["decision"] == "busy"
    with pytest.raises(orchestrator_cap.CapError, match="orca_cli_unavailable"):
        orchestrator_cap.open_sessions("codex", str(repo), cli="")  # пустой — прежний поиск


def test_open_sessions_budget_exhaustion_raises(repos, fake_orca):
    """Кончившийся бюджет — CapError: список недостоверен целиком (не «свободно»)."""
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo))])
    with pytest.raises(orchestrator_cap.CapError, match="budget_exhausted"):
        orchestrator_cap.open_sessions("codex", str(repo), budget=0.0)


def test_budget_exhausted_after_match_is_busy_incomplete(repos, fake_orca, monkeypatch):
    """Круг 6: бюджет исчерпан среди сканирования, но совпадение уже найдено —
    busy с неполным списком (записи + предупреждение budget_exhausted), а не
    исключение; найденное совпадение — в записях."""
    repo, worktree, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo)),
               _agent("s2", "codex", "working", str(worktree))])
    real_common = orchestrator_cap._candidate_common_dir
    seen: list[str] = []

    def common(path, timeout_s):
        seen.append(str(path))
        if len(seen) == 2:  # общий каталог второго кандидата: здесь бюджет кончился
            raise orchestrator_cap.CapError("budget_exhausted")
        return real_common(path, timeout_s)

    monkeypatch.setattr(orchestrator_cap, "_candidate_common_dir", common)
    records, warning = orchestrator_cap.open_sessions("codex", str(repo))
    assert [record["orca_id"] for record in records] == ["s1"]
    assert warning == "budget_exhausted"  # список помечен неполным


def test_self_orca_id_reads_env(monkeypatch):
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "orca_session_id:abc ")
    assert orchestrator_cap.self_orca_id() == "abc"
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    assert orchestrator_cap.self_orca_id() == ""


# --- cap_decision --------------------------------------------------------------

def test_cap_decision_free(repos, fake_orca):
    repo, _, _ = repos
    fake_orca([])
    assert orchestrator_cap.cap_decision("codex", str(repo), "") == {"decision": "free"}


def test_cap_decision_busy_and_only_me(repos, fake_orca):
    repo, _, _ = repos
    fake_orca([_agent("me", "codex", "working", str(repo))])
    decision = orchestrator_cap.cap_decision("codex", str(repo), "me")
    assert decision["decision"] == "busy"
    assert decision["only_me"] is True
    assert [record["orca_id"] for record in decision["recipients"]] == ["me"]
    assert decision["repo"] == "repoA"  # имя корня репозитория, не worktree
    fake_orca([_agent("me", "codex", "working", str(repo)),
               _agent("other", "codex", "working", str(repo))])
    decision = orchestrator_cap.cap_decision("codex", str(repo), "me")
    assert decision["decision"] == "busy" and decision["only_me"] is False
    assert {record["orca_id"] for record in decision["recipients"]} == {"me", "other"}


def test_cap_decision_busy_without_self_id(repos, fake_orca):
    repo, _, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(repo))])
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "busy" and decision["only_me"] is False


def test_cap_decision_does_not_assert_only_me_on_incomplete_list(repos, monkeypatch):
    """Круг 6: неполный список (бюджет кончился среди сканирования) — решение
    busy, но только_я не утверждается: за усечённой частью могут быть другие."""
    repo, _, _ = repos
    records = [{"orca_id": "me", "state": "working", "kind": "chat", "updated": 1.0}]
    monkeypatch.setattr(orchestrator_cap, "open_sessions",
                        lambda family, path, budget, **kwargs: (records, "budget_exhausted"))
    decision = orchestrator_cap.cap_decision("codex", str(repo), "me")
    assert decision["decision"] == "busy" and decision["only_me"] is False
    monkeypatch.setattr(orchestrator_cap, "open_sessions",
                        lambda family, path, budget, **kwargs: (records, None))
    decision = orchestrator_cap.cap_decision("codex", str(repo), "me")
    assert decision["decision"] == "busy" and decision["only_me"] is True


def test_cap_decision_unknown_reasons(repos, fake_orca, tmp_path):
    repo, _, _ = repos
    assert orchestrator_cap.cap_decision("codex", str(tmp_path), "") == {
        "decision": "unknown", "reason": "no_common_dir"}
    fake_orca([], truncated=True)
    assert orchestrator_cap.cap_decision("codex", str(repo), "") == {
        "decision": "unknown", "reason": "orca_snapshot_truncated"}


def test_cap_decision_no_family_is_free(repos):
    repo, _, _ = repos
    assert orchestrator_cap.cap_decision("", str(repo), "") == {"decision": "free"}


def test_cap_decision_truncated_snapshot_with_only_self_is_not_only_me(repos, fake_orca):
    """Круг 7: снимок с truncated:true и единственным видимым совпадением —
    сам отправитель: busy, но «только я» не утверждается."""
    repo, _, _ = repos
    fake_orca([])
    snapshot = {"result": {"agents": [_agent("me", "codex", "working", str(repo))],
                           "truncated": True}}
    decision = orchestrator_cap.cap_decision("codex", str(repo), "me", snapshot=snapshot)
    assert decision["decision"] == "busy" and decision["only_me"] is False


def test_last_candidate_folder_show_timeout_is_unknown_not_free(repos, fake_orca, monkeypatch):
    """Круг 8: единственный кандидат семейства — последняя запись, и orca
    worktree show для его folder: не успевает: решение unknown, не free
    (раньше запись молча пропускалась и потолок пропускал второй чат)."""
    repo, _, _ = repos
    fake_orca([_agent("x1", "claude", "working", str(repo)),
               {"hostId": "local", "kind": "chat", "orcaSessionId": "s1",
                "agent": "codex", "state": "working", "worktreeId": "folder:f1",
                "updatedAt": time.time() * 1000.0}])
    real_run = subprocess.run

    def slow_show(args, *a, **kw):
        if "worktree" in args and "show" in args:
            raise subprocess.TimeoutExpired(args, kw.get("timeout") or 0)
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", slow_show)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_timeout"


def test_candidate_discarded_only_on_proof_of_other_place(repos, fake_orca, monkeypatch, tmp_path):
    """Круг 9: кандидат отбрасывается только при доказательстве другого места
    (каталога нет или git ответил «not a git repository», как у папок ботов);
    отказ в доступе и таймаут git — кандидат не проверен, решение unknown."""
    repo, worktree, _ = repos
    plain = tmp_path / "bot-workspace"
    plain.mkdir()
    fake_orca([_agent("s1", "codex", "working", str(plain)),
               _agent("s2", "codex", "working", str(tmp_path / "gone"))])
    assert orchestrator_cap.cap_decision("codex", str(repo), "") == {"decision": "free"}

    fake_orca([_agent("s1", "codex", "working", str(worktree))])
    real_run = subprocess.run

    def denied(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            return subprocess.CompletedProcess(
                args, 128, b"", f"fatal: cannot change to '{worktree}': Permission denied\n".encode())
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", denied)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"

    def slow(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            raise subprocess.TimeoutExpired(args, kw.get("timeout") or 0)
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", slow)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"


def test_candidate_mount_boundary_diagnostic_is_accepted_strictly(repos, fake_orca, monkeypatch):
    """Git на отдельном mount (/tmp tmpfs) отвечает двухстрочной диагностикой
    Stopping at filesystem boundary: это доказательство «не git-репо» (free),
    а обрезанная или поддельная строка без точной второй строки остаётся unknown."""
    repo, worktree, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(worktree))])
    real_run = subprocess.run

    def boundary(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            return subprocess.CompletedProcess(
                args, 128, b"",
                b"fatal: not a git repository (or any parent up to mount point /tmp)\n"
                b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n",
            )
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", boundary)
    assert orchestrator_cap.cap_decision("codex", str(repo), "") == {"decision": "free"}

    def spoofed(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            return subprocess.CompletedProcess(
                args, 128, b"",
                b"fatal: not a git repository (or any parent up to mount point /tmp)\n"
                b"fatal: permission denied\n",
            )
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", spoofed)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"

    for malformed in (
        b"fatal: not a git repository (or any parent up to mount point /tmp)\n"
        b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n\n",
        b"\nfatal: not a git repository (or any of the parent directories): .git\n",
        b"fatal: not a git repository (or any parent up to mount point /tmp)\x0b"
        b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n",
    ):
        def bad(args, *a, _payload=malformed, **kw):
            if args[:1] == ["git"] and str(worktree) in args:
                return subprocess.CompletedProcess(args, 128, b"", _payload)
            return real_run(args, *a, **kw)

        monkeypatch.setattr(orchestrator_cap.subprocess, "run", bad)
        decision = orchestrator_cap.cap_decision("codex", str(repo), "")
        assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"


def test_candidate_proof_is_exact_lstat_and_git_message(repos, fake_orca, monkeypatch):
    """Круг 10: lstat с EACCES (нет прохода через родительский каталог) — не
    доказательство отсутствия; ошибка git, в тексте которой путь содержит
    «not a git repository» (dubious ownership), — не диагноз «не git».
    Оба случая — unknown, не free."""
    repo, worktree, _ = repos
    fake_orca([_agent("s1", "codex", "working", str(worktree))])
    real_lstat = orchestrator_cap.os.lstat

    def no_access(path, *a, **kw):
        if str(path) == str(worktree):
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.os, "lstat", no_access)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"
    monkeypatch.setattr(orchestrator_cap.os, "lstat", real_lstat)

    real_run = subprocess.run

    def dubious(args, *a, **kw):
        if args[:1] == ["git"] and str(worktree) in args:
            return subprocess.CompletedProcess(
                args, 128, b"",
                b"fatal: detected dubious ownership in repository at "
                b"'/srv/not a git repository/wt'\n")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(orchestrator_cap.subprocess, "run", dubious)
    decision = orchestrator_cap.cap_decision("codex", str(repo), "")
    assert decision["decision"] == "unknown" and decision["reason"] == "record_unchecked"
