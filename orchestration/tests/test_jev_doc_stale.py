"""doc_stale: сплиттер, предфильтр, fail-closed, recorded-answers, CLI.

Всё без живой сети, кроме fixture-замера (2-й реальный прогон наряда,
fixtures/doc_stale/recorded.json): mock-бэкенд и подложный client.backend_ask.
Мутация expect-лейбла в recorded.json красит recorded-тест (гейт G4).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from orchestration.jev import client, doc_stale, rules

REPO = Path(__file__).resolve().parent.parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "doc_stale"


def _patch_history(monkeypatch, subjects=("подложный коммит 21.09: смена умолчаний",)):
    """Подложный _history: фиксированные дата/subjects, git не нужен."""
    calls = []

    def fake_history(repo_root, rel, start=None):
        calls.append(rel)
        return "2026-09-20 10:00:00 +0200", list(subjects)

    monkeypatch.setattr(doc_stale, "_history", fake_history)
    return calls


# --- сплиттер секций ---

def test_splitter_heading_levels_and_preamble():
    text = ("до первого заголовка\n"
            "\n"
            "# Один\n"
            "\n"
            "текст один\n"
            "## Два\n"
            "\n"
            "текст два\n"
            "#### Четыре\n"
            "\n"
            "не граница\n"
            "### Три\n"
            "\n"
            "текст три\n")
    sections = doc_stale.split_sections(text, 1)
    assert [s[1] for s in sections] == ["(preamble)", "Один", "Два", "Три"]
    assert "#### Четыре" in sections[2][2] and "не граница" in sections[2][2]
    assert sections[3][0] == 12  # строка заголовка «### Три»


def test_splitter_min_chars_skips_short_sections():
    text = "# А\n\nкоротко\n\n## Б\n\n" + "длинный текст " * 40
    sections = doc_stale.split_sections(text, 200)
    assert [s[1] for s in sections] == ["Б"]


def test_splitter_first_line_heading_is_not_preamble():
    """Возврат attempt 1: файл, начинающийся с `#`, не даёт (preamble)."""
    text = "# Верхний\n\n" + "тело секции " * 40 + "\n## Второй\n\n" + "ещё тело " * 40
    sections = doc_stale.split_sections(text, 50)
    assert [s[1] for s in sections] == ["Верхний", "Второй"]
    assert sections[0][0] == 1
    assert "(preamble)" not in [s[1] for s in sections]


# --- scan: один запрос на секцию, форма state, сортировка, предфильтр ---

def test_scan_one_request_per_section_state_shape_and_sort(monkeypatch):
    _patch_history(monkeypatch)
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append(json.loads(state))
        return ({"doc_stale": {"type": "noul", "noul": 0.5}}, {"cost": 0.0})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdicts, not_candidate, cost, degraded = doc_stale.scan([str(FIXTURES)])
    assert len(seen) == 10 and not_candidate == 0 and cost == 0.0
    assert degraded is False
    for state in seen:
        assert set(state) == {"path", "heading", "section",
                              "doc_last_commit", "commits_since"}
        assert state["commits_since"] == ["подложный коммит 21.09: смена умолчаний"]
    nouls = [v.noul for v in verdicts]
    assert nouls == sorted(nouls, reverse=True)


def test_scan_newest_file_without_commits_since_is_not_candidate(monkeypatch, tmp_path):
    (tmp_path / "a.md").write_text("# А\n\n" + "текст " * 60, encoding="utf-8")
    monkeypatch.setattr(doc_stale, "_repo_of", lambda p: (str(tmp_path), "a.md"))
    monkeypatch.setattr(doc_stale, "_history",
                        lambda repo_root, rel, start=None: ("2026-09-21 10:00:00 +0200", []))

    def forbidden(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise AssertionError("not_candidate не должен доходить до Jev")

    monkeypatch.setattr(client, "backend_ask", forbidden)
    verdicts, not_candidate, cost, degraded = doc_stale.scan([str(tmp_path)])
    assert verdicts == [] and not_candidate == 1 and cost == 0.0
    assert degraded is False


def test_history_and_repo_of_on_real_tmp_repo(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args, date=None):
        run_env = dict(env)
        if date:
            run_env["GIT_AUTHOR_DATE"] = run_env["GIT_COMMITTER_DATE"] = date
        subprocess.run(["git", *args], cwd=tmp_path, env=run_env, check=True,
                       capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "OLD.md").write_text("# старый\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "старый коммит", date="2026-09-20T10:00:00")
    (tmp_path / "NEW.md").write_text("# новый\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "свежий коммит", date="2026-09-21T10:00:00")
    repo_root, rel = doc_stale._repo_of(str(tmp_path / "OLD.md"))
    assert rel == "OLD.md"
    last, subjects = doc_stale._history(repo_root, rel)
    assert last.startswith("2026-09-20") and subjects == ["свежий коммит"]


# --- fail-closed и mock ---

def test_jev_unavailable_fails_closed(monkeypatch):
    """Возврат attempt 1: сбой Jev — НОЛЬ вердиктов, degraded=True (наряд и
    докстринг), а не заготовки с degraded."""
    _patch_history(monkeypatch)

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("нет ключа")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdicts, not_candidate, cost, degraded = doc_stale.scan([str(FIXTURES)])
    assert verdicts == [] and degraded is True and cost == 0.0
    assert not_candidate == 0


def test_mock_backend_marks_all_stale(monkeypatch):
    _patch_history(monkeypatch)
    verdicts, not_candidate, cost, degraded = doc_stale.scan([str(FIXTURES)],
                                                             backend="mock")
    assert len(verdicts) == 10 and not_candidate == 0 and cost == 0.0
    assert degraded is False
    assert all(v.stale is True and v.noul == 1.0 and v.degraded is False
               for v in verdicts)


# --- recorded-answers: реальные нул 2-го прогона ---

def test_recorded_answers_separate_labels_across_threshold():
    recorded = json.loads((FIXTURES / "recorded.json").read_text(encoding="utf-8"))
    threshold = rules.DOC_STALE_THRESHOLD
    assert recorded["threshold"] == threshold
    for heading, row in recorded["sections"].items():
        if row["expect"] == "stale":
            assert row["noul"] > threshold, f"{heading}: stale {row['noul']} <= {threshold}"
        else:
            assert row["noul"] < threshold, f"{heading}: current {row['noul']} >= {threshold}"


def test_recorded_labels_cover_fixture_sections(monkeypatch):
    _patch_history(monkeypatch)
    verdicts, _, _, _ = doc_stale.scan([str(FIXTURES)], backend="mock")
    headings = {v.heading for v in verdicts}
    recorded = json.loads((FIXTURES / "recorded.json").read_text(encoding="utf-8"))
    assert set(recorded["sections"]) <= headings
    stale = [h for h, r in recorded["sections"].items() if r["expect"] == "stale"]
    current = [h for h, r in recorded["sections"].items() if r["expect"] == "current"]
    assert len(stale) >= 3 and len(current) >= 3


# --- CLI ---

def _run_cli(argv, env_extra=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENROUTER_API_KEY", "JEV_BACKEND")}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "orchestration.jev.doc_stale", *argv],
                          capture_output=True, text=True, check=False,
                          cwd=str(REPO), env=env, timeout=120)


def test_cli_mock_json_sorted_with_fields():
    r = _run_cli(["--roots", str(FIXTURES), "--since", "2026-09-20T09:00",
                  "--backend", "mock", "--json"], {"JEV_ALLOW_MOCK": "1"})
    assert r.returncode == 0, r.stderr
    verdicts = json.loads(r.stdout)
    assert len(verdicts) == 10
    assert set(verdicts[0]) == {"path", "line", "heading", "commit",
                                "noul", "stale", "degraded"}
    nouls = [v["noul"] for v in verdicts]
    assert nouls == sorted(nouls, reverse=True)


def test_cli_mock_table_and_footer():
    r = _run_cli(["--roots", "orchestration/docs", "--backend", "mock"],
                 {"JEV_ALLOW_MOCK": "1"})
    assert r.returncode == 0, r.stderr
    footer = r.stdout.splitlines()[-1]
    assert re.search(r"doc_stale: \d+ stale of \d+ sections \(\d+ not_candidate\), "
                     r"\$[\d.]+, degraded=(True|False)", footer), footer


def test_cli_no_key_is_degraded_rc_zero():
    r = _run_cli(["--roots", str(FIXTURES), "--since", "2026-09-20T09:00"])
    assert r.returncode == 0, r.stderr
    assert "0 stale of" in r.stdout and "degraded=True" in r.stdout
    assert "Traceback" not in r.stderr


def test_cli_keyed_without_wrapper_degrades(monkeypatch):
    r = _run_cli(["--roots", str(FIXTURES), "--since", "2026-09-20T09:00", "--keyed"],
                 {"JEV_KEY_CMD": "", "JEV_KEYED": ""})
    assert r.returncode == 0, r.stderr
    assert "degraded=True" in r.stdout and "0 stale of" in r.stdout
    assert "Traceback" not in r.stderr


def test_cli_keyed_with_key_in_env_answers_directly(monkeypatch, capsys):
    """(+) --keyed и ключ уже в окружении: reexec не поднимается, вердикты из
    локального прогона (подложный ask)."""
    _patch_history(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    calls = []
    monkeypatch.setattr(doc_stale.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(list(argv)))

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        return ({"doc_stale": {"type": "noul", "noul": 1.0}}, {"cost": 0.0})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    rc = doc_stale.main(["--roots", str(FIXTURES), "--json", "--keyed"])
    verdicts = json.loads(capsys.readouterr().out)
    assert rc == 0 and calls == []
    assert len(verdicts) == 10
    assert verdicts[0]["stale"] is True and verdicts[0]["degraded"] is False
