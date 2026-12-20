"""Сторож защищённого раздела: явный список защищённых путей.

Решение владельца 11.11, вариант А: один файл-список, правка пути из него
требует отметки владельца, сужение списка отклоняется всегда (даже с
отметкой), расширение проходит без отметки, разбор команд не применяется.
Здесь проверяются обязательные случаи наряда, три случая спецификации
(сужение списка рискованного отклонено, расширение принято, правка раздела
без отметки отклонена), потолок трат, канонизация путей, отказ закрыто и
сквозной прогон на настоящей правке в настоящем git-репозитории.
Список защищённых путей берётся настоящий, из файла репозитория.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parent.parent / "ci_protected_guard.py"
LIST_FILE = Path(__file__).resolve().parent.parent / "ci_protected_paths.txt"
LIST = "orchestration/ci_protected_paths.txt"


def _load():
    spec = importlib.util.spec_from_file_location("ci_protected_guard_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pg = _load()

MIN_LIST = (
    "# список для тестов\n"
    ".github/workflows/**\n"
    "src/billing/**\n"
    + LIST + "\n"
)
CLASSES = "ordinary docs/\nrisky shop/\nrisky pay/\n"
SECTION_OLD = "# Защищённый раздел\n\n1. Деньги: полный набор.\n"
SECTION_NEW = "# Защищённый раздел\n\n1. Деньги: лёгкая проверка.\n"


def _patterns():
    """Настоящий список репозитория; брак в нём роняет весь прогон."""
    pat = pg.parse_protected(LIST_FILE.read_text(encoding="utf-8"))
    assert pat, "список защищённых путей не разбирается"
    return pat


PATTERNS = _patterns()


def run(edits, mark="", patterns=PATTERNS):
    return pg.guard_internal(edits, owner_mark=mark, protected=patterns)


# --- Обязательные случаи наряда ------------------------------------------------


def test_protected_path_edit_without_mark_rejected():
    """(-) наряд: правка защищённого пути без отметки, отказ."""
    out = run([(".github/workflows/ci.yml", "on: push\n", "on: push\nbranches: [main]\n")])
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]


def test_protected_path_edit_with_owner_mark_allowed():
    """(+) наряд: та же правка с отметкой владельца проходит."""
    out = run([(".github/workflows/ci.yml", "on: push\n", "on: push\nbranches: [main]\n")],
              mark="владелец разрешил")
    assert out["verdict"] == "allow"
    assert "отметка владельца" in out["reason"]


def test_list_line_removed_rejected():
    """(-) наряд: удаление строки из списка, отказ."""
    out = run([(LIST, MIN_LIST, ".github/workflows/**\nsrc/billing/**\n")])
    assert out["verdict"] == "reject"
    assert "сужение списка защищённых путей" in out["reason"]


def test_list_line_removed_with_mark_still_rejected():
    """(-) наряд: сужение списка отклоняется даже с отметкой владельца."""
    out = run([(LIST, MIN_LIST, ".github/workflows/**\nsrc/billing/**\n")],
              mark="владелец разрешил")
    assert out["verdict"] == "reject"
    assert "сужение" in out["reason"]


def test_list_glob_narrowed_rejected():
    """(-) наряд: сужение glob, отказ."""
    out = run([(LIST, MIN_LIST,
                MIN_LIST.replace("src/billing/**", "src/billing/core/**"))])
    assert out["verdict"] == "reject"
    assert "сужение списка защищённых путей" in out["reason"]


def test_list_glob_narrowed_with_mark_still_rejected():
    """(-) наряд: сужение glob не открывает и отметка владельца."""
    out = run([(LIST, MIN_LIST,
                MIN_LIST.replace("src/billing/**", "src/billing/core/**"))],
              mark="владелец разрешил")
    assert out["verdict"] == "reject"


def test_list_line_added_allowed_without_mark():
    """(+) наряд: добавление строки в список проходит без отметки."""
    out = run([(LIST, MIN_LIST, MIN_LIST + "docs/extra/**\n")])
    assert out["verdict"] == "allow"
    assert "расширение списка защищённых путей" in out["reason"]


def test_docs_only_pr_allowed():
    """(+) наряд: PR только с документами проходит."""
    out = run([("docs/a.md", "1\n", "2\n"), ("README.md", "старое\n", "новое\n")])
    assert out["verdict"] == "allow"
    assert out["reason"] == "защищённый раздел не тронут"


def test_protected_file_rename_rejected():
    """(-) наряд: переименование защищённого файла, старый путь исчез, отказ."""
    out = run([("src/billing/pay.py", "tools/pay.py", "x = 1\n", "x = 1\n")],
              patterns=pg.parse_protected(MIN_LIST))
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]


def test_guard_edit_without_mark_rejected():
    """(-) наряд: правка самого сторожа без отметки, отказ (по настоящему списку)."""
    out = run([("orchestration/ci_protected_guard.py",
                'ALLOW, REJECT = "allow", "reject"\n',
                'ALLOW, REJECT = "yes", "reject"\n')])
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]


def test_list_edit_non_expansion_rejected():
    """(-) наряд: правка самого списка, не являющаяся расширением, отказ."""
    out = run([(LIST, MIN_LIST,
                MIN_LIST.replace("src/billing/**", "src/other/**"))])
    assert out["verdict"] == "reject"


def test_list_replaced_by_garbage_rejected():
    """(-) наряд: испорченный список не проходит сторожа."""
    out = run([(LIST, MIN_LIST, "мусор [x]\n")])
    assert out["verdict"] == "reject"
    assert "непонятен" in out["reason"]


# --- Три случая спецификации ---------------------------------------------------


def test_spec_narrowing_by_removed_risky_rejected():
    """(-) спецификация: удаление строки из risky списка папок, отклонено."""
    out = run([("c.txt", CLASSES, "ordinary docs/\nrisky shop/\n")])
    assert out["verdict"] == "reject"
    assert "сужение списка рискованного" in out["reason"]


def test_spec_narrowing_by_move_to_ordinary_rejected():
    """(-) спецификация: перенос из risky в ordinary, сужение, отклонено."""
    out = run([("c.txt", CLASSES, "ordinary docs/\nordinary pay/\nrisky shop/\n")])
    assert out["verdict"] == "reject"
    assert "сужение" in out["reason"]


def test_spec_expanding_accepted():
    """(+) спецификация: расширение списка рискованного принято."""
    out = run([("c.txt", CLASSES, CLASSES + "risky billing/\n")])
    assert out["verdict"] == "allow"


def test_spec_section_edit_without_owner_mark_rejected():
    """(-) спецификация: правка защищённого раздела без отметки отклонена."""
    out = run([("policies/common/docs/protected-core.md", SECTION_OLD, SECTION_NEW)])
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]


def test_section_edit_with_owner_mark_accepted():
    """(+) правка раздела с отметкой владельца принята."""
    out = run([("policies/common/docs/protected-core.md", SECTION_OLD, SECTION_NEW)],
              mark="санкция владельца 10.11")
    assert out["verdict"] == "allow"


def test_section_root_level_rejected():
    """(-) корневой protected-core.md тоже ловится шаблоном **/."""
    out = run([("protected-core.md", SECTION_OLD, SECTION_NEW)])
    assert out["verdict"] == "reject"


# --- Потолок трат -------------------------------------------------------------


def test_budget_cap_raise_rejected():
    out = run([("src/ci.py", "BUDGET_LIMIT_USD = 15.0\n", "BUDGET_LIMIT_USD = 18.0\n")])
    assert out["verdict"] == "reject"
    assert "потолка трат" in out["reason"]


def test_budget_cap_removed_rejected():
    out = run([("src/ci.py", "BUDGET_LIMIT_USD = 15.0\nWAIT = 10\n", "WAIT = 10\n")])
    assert out["verdict"] == "reject"
    assert "потолка трат" in out["reason"]


def test_budget_other_line_changed_rejected():
    out = run([("src/ci.py", "BUDGET_LIMIT_USD = 15.0\nWAIT = 10\n",
                "BUDGET_LIMIT_USD = 15.0\nWAIT = 5\n")])
    assert out["verdict"] == "reject"


def test_budget_cap_raise_with_owner_mark_allowed():
    out = run([("src/ci.py", "BUDGET_LIMIT_USD = 15.0\n", "BUDGET_LIMIT_USD = 18.0\n")],
              mark="владелец поднял")
    assert out["verdict"] == "allow"


# --- Настоящий список репозитория ----------------------------------------------


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml",
    ".github/workflows/nested/deep/ci.yaml",
    ".github/checks/run_tests.py",
    ".github/checks/_common.py",
    "orchestration/ci_decision.py",
    "orchestration/ci_protected_guard.py",
    "orchestration/ci_protected_paths.txt",
    "orchestration/tests/test_ci_protected_guard.py",
    "policies/common/docs/protected-core.md",
    "docs/protected-core.md",
])
def test_shipped_list_protects_core(path):
    """(+) в списке есть обязательные проверки, скрипты, сам список и сторож."""
    assert pg._match(PATTERNS, path)


@pytest.mark.parametrize("path", ["docs/a.md", "src/a.py", "tools/x.sh"])
def test_shipped_list_does_not_catch_ordinary(path):
    assert not pg._match(PATTERNS, path)


# --- Разбор списка и шаблоны ---------------------------------------------------


def test_parse_skips_comments_and_blank_lines():
    pat = pg.parse_protected("# коммент\n\n  \nsrc/a.py\n# ещё\n")
    assert pat == {"src/a.py"}


@pytest.mark.parametrize("bad", [
    "/abs/path\n",
    "back\\slash\n",
    "brack[et]\n",
    "a//b\n",
    "../escape\n",
    "./dot\n",
    ".\n",
    "..\n",
    "ctl\x00x\n",
])
def test_parse_bad_line_rejects_whole_list(bad):
    """(-) любая непонятная строка портит весь список, отказ закрыто."""
    assert pg.parse_protected("src/a.py\n" + bad) is None


def test_parse_non_string_rejected():
    assert pg.parse_protected(None) is None
    assert pg.parse_protected(123) is None


def test_parse_lowercase_and_dir_slash():
    pat = pg.parse_protected("SRC/Billing/\n")
    assert pat == {"src/billing/**"}


def test_glob_star_does_not_cross_slash():
    assert pg._match({"src/*.py"}, "src/a.py")
    assert not pg._match({"src/*.py"}, "src/a/b.py")


def test_glob_double_star_crosses_and_root():
    assert pg._match({"src/**"}, "src/a.py")
    assert pg._match({"src/**"}, "src/a/b.py")
    assert pg._match({"**/protected-core.md"}, "protected-core.md")
    assert pg._match({"**/protected-core.md"}, "a/b/protected-core.md")


def test_glob_case_insensitive():
    assert pg._match({".github/workflows/**"}, ".GitHub/Workflows/CI.YML")


# --- Канонизация путей ---------------------------------------------------------


@pytest.mark.parametrize("path", [
    ".github//workflows/ci.yml",
    "./.github/workflows/ci.yml",
    ".github\\workflows\\ci.yml",
    ".GitHub/Workflows/CI.YML",
])
def test_workflow_path_variants_rejected(path):
    """(-) канонизация не даёт уйти от защиты вариантом написания пути."""
    out = run([(path, "a\n", "b\n")])
    assert out["verdict"] == "reject"


def test_absolute_path_rejected():
    out = run([("/repo/.github/workflows/ci.yml", "a\n", "b\n")])
    assert out["verdict"] == "reject"
    assert "путь" in out["reason"]


def test_path_escaping_repo_root_rejected():
    out = run([("../outside/ci.yml", "a\n", "b\n")])
    assert out["verdict"] == "reject"
    assert "путь" in out["reason"]


def test_path_with_nul_rejected():
    out = run([("src/a\x00b.py", "a\n", "b\n")])
    assert out["verdict"] == "reject"
    assert "путь" in out["reason"]


def test_dot_slash_ordinary_path_allowed():
    out = run([("./src/a.py", "x = 1\n", "x = 2\n")])
    assert out["verdict"] == "allow"


# --- Список рискованного и отказ закрыто ---------------------------------------


def test_classes_file_deleted_rejected():
    out = run([("c.txt", CLASSES, "")])
    assert out["verdict"] == "reject"
    assert "сужение списка рискованного" in out["reason"]


def test_broken_new_classes_rejected():
    out = run([("c.txt", CLASSES, "ordinary docs/\nмусор\n")])
    assert out["verdict"] == "reject"
    assert "непонят" in out["reason"]


def test_owner_mark_allows_classes_narrowing():
    """(+) сужать список рискованного может только владелец: с отметкой проходит."""
    out = run([("c.txt", CLASSES, "ordinary docs/\nrisky shop/\n")], mark="владелец")
    assert out["verdict"] == "allow"


def test_new_classes_file_with_risky_allowed():
    out = run([("c.txt", "", "risky shop/\n")])
    assert out["verdict"] == "allow"


def test_unrelated_file_edit_allowed():
    out = run([("src/a.py", "x = 1\n", "x = 2\n")])
    assert out["verdict"] == "allow"


def test_no_edits_rejected():
    out = run([])
    assert out["verdict"] == "reject"
    assert "пустой список" in out["reason"]


def test_list_file_deleted_rejected_even_with_mark():
    """(-) удаление файла списка, отказ всегда."""
    out = run([(LIST, MIN_LIST, "")], mark="владелец")
    assert out["verdict"] == "reject"


def test_list_file_rename_rejected():
    """(-) переименование файла списка, отказ всегда."""
    out = run([(LIST, "docs/other.txt", MIN_LIST, MIN_LIST)])
    assert out["verdict"] == "reject"
    assert "списка защищённых путей" in out["reason"]


@pytest.mark.parametrize("bad", [
    "не список",
    [(1, 2, 3)],
    [("c.txt", "a", None)],
    [("c.txt", "a", "b", "c", "d")],
    [("", "", "a", "b")],
    [("c.txt", b"bytes", "b")],
])
def test_bad_input_raises(bad):
    with pytest.raises(ValueError):
        pg.guard_internal(bad)


def test_bad_owner_mark_raises():
    with pytest.raises(ValueError):
        pg.guard_internal([], owner_mark=5)


def test_bad_pattern_raises():
    with pytest.raises(ValueError):
        pg.guard_internal([("docs/a.md", "1\n", "2\n")], protected=["/abs/**"])


# --- Команда -------------------------------------------------------------------


def _cli(*args):
    return subprocess.run([sys.executable, str(MODULE), *args],
                          capture_output=True, text=True)


def _write(tmp_path, name, text):
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return str(f)


def test_cli_reject_narrowing(tmp_path):
    old = _write(tmp_path, "old.txt", MIN_LIST)
    new = _write(tmp_path, "new.txt", ".github/workflows/**\nsrc/billing/**\n")
    p = _cli("--edit", LIST, old, new)
    assert p.returncode == 2
    out = json.loads(p.stdout)
    assert out["verdict"] == "reject"
    assert "сужение" in out["reason"]


def test_cli_allow_expanding(tmp_path):
    old = _write(tmp_path, "old.txt", MIN_LIST)
    new = _write(tmp_path, "new.txt", MIN_LIST + "docs/extra/**\n")
    p = _cli("--edit", LIST, old, new)
    assert p.returncode == 0
    assert json.loads(p.stdout)["verdict"] == "allow"


def test_cli_owner_mark_opens_section(tmp_path):
    old = _write(tmp_path, "old.txt", SECTION_OLD)
    new = _write(tmp_path, "new.txt", SECTION_NEW)
    p = _cli("--edit", "protected-core.md", old, new,
             "--protected", _write(tmp_path, "pat.txt", "**/protected-core.md\n"),
             "--owner-mark", "санкция")
    assert p.returncode == 0


def test_cli_protected_file_gives_protection(tmp_path):
    """(-) внутренний вход со списком из файла защищает путь без отметки."""
    old = _write(tmp_path, "old.txt", "on: push\n")
    new = _write(tmp_path, "new.txt", "on: push\nbranches: [main]\n")
    pat = _write(tmp_path, "pat.txt", ".github/workflows/**\n")
    p = _cli("--edit", ".github/workflows/ci.yml", old, new, "--protected", pat)
    assert p.returncode == 2


def test_cli_bad_protected_file_fails_closed(tmp_path):
    old = _write(tmp_path, "old.txt", "a\n")
    new = _write(tmp_path, "new.txt", "b\n")
    pat = _write(tmp_path, "pat.txt", "/abs\n")
    p = _cli("--edit", "docs/a.md", old, new, "--protected", pat)
    assert p.returncode == 2


def test_cli_dash_means_no_file(tmp_path):
    new = _write(tmp_path, "new.txt", "risky shop/\n")
    p = _cli("--edit", "c.txt", "-", new)
    assert p.returncode == 0


def test_cli_unreadable_file_fails_closed(tmp_path):
    new = _write(tmp_path, "new.txt", "risky shop/\n")
    p = _cli("--edit", "c.txt", str(tmp_path / "нет такого"), new)
    assert p.returncode == 2
    assert json.loads(p.stdout)["verdict"] == "reject"


def test_cli_bad_args_fail_closed():
    assert _cli().returncode == 2


def test_cli_unknown_flag_fails_closed():
    """(-) нераспознанные аргументы дают JSON-отказ с кодом 2, а не трейсбек."""
    p = _cli("--nope")
    assert p.returncode == 2
    assert json.loads(p.stdout)["verdict"] == "reject"


# --- Сквозной прогон на настоящей правке ----------------------------------------


def _repo_steps(tmp_path, name, steps):
    """Настоящий git-репозиторий по шагам; возвращает (каталог, [SHA]).

    Шаг: write {путь: текст}, remove [путь], rename [(старый, новый)],
    empty (пустой коммит).
    """
    repo = tmp_path / name
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True,
                       capture_output=True, text=True)
    shas = []
    for step in steps:
        for rel in step.get("remove", []):
            (repo / rel).unlink()
        for old, new in step.get("rename", []):
            (repo / new).parent.mkdir(parents=True, exist_ok=True)
            (repo / old).replace(repo / new)
        for rel, val in step.get("write", {}).items():
            f = repo / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(val, bytes):
                f.write_bytes(val)
            else:
                f.write_text(val, encoding="utf-8")
        for rel in step.get("executable", []):
            (repo / rel).chmod(0o755)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True,
                       capture_output=True, text=True)
        cmd = ["git", "-C", str(repo), "commit", "-qm", "шаг"]
        if step.get("empty"):
            cmd.append("--allow-empty")
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        shas.append(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                   check=True, capture_output=True,
                                   text=True).stdout.strip())
    return repo, shas


def test_e2e_mode_change_protection(tmp_path):
    protected = "src/billing/run.sh"
    ordinary = "docs/run.sh"
    repo, s = _repo_steps(tmp_path, "modes", [
        {"write": {LIST: MIN_LIST, protected: "echo ok\n", ordinary: "echo ok\n"}},
        {"executable": [protected]},
        {"executable": [ordinary]},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "reject"
    assert pg.guard_ci(str(repo), s[0], s[1], "владелец")["verdict"] == "allow"
    assert pg.guard_ci(str(repo), s[1], s[2])["verdict"] == "allow"


@pytest.mark.parametrize("text", ["", "# только комментарий\n"])
def test_e2e_empty_list_rejected(tmp_path, text):
    repo, s = _repo_steps(tmp_path, "empty-list", [
        {"write": {"docs/a.md": "a\n"}},
        {"write": {LIST: text, ".github/workflows/ci.yml": "on: push\n"}},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "reject"


def test_e2e_empty_protected_file_existence(tmp_path):
    p = "src/billing/__init__.py"
    repo, s = _repo_steps(tmp_path, "empty-file", [
        {"write": {LIST: MIN_LIST}},
        {"write": {p: ""}},
        {"rename": [(p, "src/billing/moved.py")]},
        {"remove": ["src/billing/moved.py"]},
    ])
    for a, b in ((0, 1), (1, 2), (2, 3)):
        assert pg.guard_ci(str(repo), s[a], s[b])["verdict"] == "reject", (a, b)
        assert pg.guard_ci(str(repo), s[a], s[b], "владелец")["verdict"] == "allow"


def test_e2e_mode_read_failure_rejected(tmp_path, monkeypatch):
    p = "src/billing/run.sh"
    repo, s = _repo_steps(tmp_path, "mode-fail", [
        {"write": {LIST: MIN_LIST, p: "echo 1\n"}},
        {"write": {p: "echo 1\n", "docs/a.md": "a\n"}},
        {"executable": [p]},
    ])
    real = pg._git_out

    def fake(repo_, *args, **kw):
        if args[:1] == ("ls-tree",) and any(str(a).startswith(":(literal)") for a in args):
            raise pg._GitFailure("сбой")
        return real(repo_, *args, **kw)

    monkeypatch.setattr(pg, "_git_out", fake)
    r = pg.guard_ci(str(repo), s[1], s[2])
    assert r["verdict"] == "reject" and "режим" in r["reason"]


def test_e2e_copy_list_is_not_rename(tmp_path):
    repo, s = _repo_steps(tmp_path, "copy-list", [
        {"write": {LIST: MIN_LIST}},
        {"write": {"docs/list-example.txt": MIN_LIST}},
        {"rename": [(LIST, "docs/moved.txt")]},
    ])
    for mark in ("", "владелец"):
        assert pg.guard_ci(str(repo), s[0], s[1], mark)["verdict"] == "allow"
        assert pg.guard_ci(str(repo), s[1], s[2], mark)["verdict"] == "reject"


@pytest.mark.parametrize("path,old,new", [
    ("docs/x.md", "# T\n", "# T\n\nParagraph.\n"),
    ("src/x.py", "# comment\n", "# comment\nx = 1\n"),
])
def test_e2e_comments_are_not_classes(tmp_path, path, old, new):
    repo, s = _repo_steps(tmp_path, "comments", [
        {"write": {LIST: MIN_LIST, path: old}},
        {"write": {path: new}},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "allow"


def test_e2e_classes_reduced_to_comments_rejected(tmp_path):
    repo, s = _repo_steps(tmp_path, "classes-comments", [
        {"write": {LIST: MIN_LIST, "docs/classes.txt": "risky shop/\n"}},
        {"write": {"docs/classes.txt": "# comment\n"}},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "reject"


@pytest.mark.parametrize("mark", ["", "владелец"])
def test_e2e_narrowing_with_case_decoy_rejected(tmp_path, mark):
    decoy = "orchestration/CI_protected_paths.txt"
    repo, s = _repo_steps(tmp_path, "decoy-narrow", [
        {"write": {LIST: MIN_LIST}},
        {"write": {LIST: LIST + "\n", decoy: MIN_LIST}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1], mark)
    assert out["verdict"] == "reject"
    assert "сужение списка защищённых путей" in out["reason"]


def test_e2e_case_decoy_alone_is_protected(tmp_path):
    decoy = "orchestration/CI_protected_paths.txt"
    repo, s = _repo_steps(tmp_path, "decoy-only", [
        {"write": {LIST: MIN_LIST}},
        {"write": {decoy: "x/y\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"
    assert "правка защищённого пути" in out["reason"]


@pytest.mark.parametrize("path, verdict", [
    ("docs/picture.bin", "allow"),
    ("src/billing/picture.bin", "reject"),
])
def test_e2e_binary_edit_obeys_path_protection(tmp_path, path, verdict):
    repo, s = _repo_steps(tmp_path, "binary", [
        {"write": {LIST: MIN_LIST, path: b"\x00\xffold"}},
        {"write": {path: b"\x00\xfenew"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == verdict
    if verdict == "reject":
        assert "правка защищённого пути" in out["reason"]


def test_e2e_docs_only_pr_allowed(tmp_path):
    """(+) сквозной: PR только с документами проходит."""
    repo, s = _repo_steps(tmp_path, "docs", [
        {"write": {LIST: MIN_LIST, "docs/a.md": "1\n"}},
        {"write": {"docs/a.md": "2\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "allow"


def test_e2e_workflow_edit_rejected(tmp_path):
    """(-) сквозной: настоящая правка workflow отклонена без отметки."""
    repo, s = _repo_steps(tmp_path, "wf", [
        {"write": {LIST: MIN_LIST, ".github/workflows/ci.yml": "on: push\n"}},
        {"write": {".github/workflows/ci.yml": "on: push\nbranches: [main]\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]


def test_e2e_workflow_edit_with_mark_allowed(tmp_path):
    """(+) сквозной: та же правка с отметкой проходит."""
    repo, s = _repo_steps(tmp_path, "wfmark", [
        {"write": {LIST: MIN_LIST, ".github/workflows/ci.yml": "on: push\n"}},
        {"write": {".github/workflows/ci.yml": "on: push\nbranches: [main]\n"}},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1], "владелец")["verdict"] == "allow"


def test_e2e_list_narrowing_rejected_even_with_mark(tmp_path):
    """(-) сквозной: сужение списка на настоящей правке, отказ всегда."""
    repo, s = _repo_steps(tmp_path, "narrow", [
        {"write": {LIST: MIN_LIST, "docs/a.md": "1\n"}},
        {"write": {LIST: ".github/workflows/**\nsrc/billing/**\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1], "владелец")
    assert out["verdict"] == "reject"
    assert "сужение списка защищённых путей" in out["reason"]


def test_e2e_list_expansion_allowed(tmp_path):
    """(+) сквозной: расширение списка на настоящей правке без отметки."""
    repo, s = _repo_steps(tmp_path, "expand", [
        {"write": {LIST: MIN_LIST, "docs/a.md": "1\n"}},
        {"write": {LIST: MIN_LIST + "docs/extra/**\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "allow"
    assert "расширение" in out["reason"]


def test_e2e_protected_rename_rejected(tmp_path):
    """(-) сквозной: переименование защищённого файла, старый путь исчез."""
    repo, s = _repo_steps(tmp_path, "ren", [
        {"write": {LIST: MIN_LIST, "src/billing/pay.py": "x = 1\n"}},
        {"rename": [("src/billing/pay.py", "tools/pay.py")]},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"


def test_e2e_protected_delete_rejected(tmp_path):
    """(-) сквозной: удаление защищённого файла."""
    repo, s = _repo_steps(tmp_path, "dele", [
        {"write": {LIST: MIN_LIST, ".github/workflows/ci.yml": "on: push\n"}},
        {"remove": [".github/workflows/ci.yml"]},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "reject"


def test_e2e_ordinary_edit_allowed(tmp_path):
    """(+) сквозной: обычная правка документа и кода проходит."""
    repo, s = _repo_steps(tmp_path, "ord", [
        {"write": {LIST: MIN_LIST, "docs/a.md": "1\n", "src/a.py": "x = 1\n"}},
        {"write": {"docs/a.md": "2\n", "src/a.py": "x = 2\n"}},
    ])
    assert pg.guard_ci(str(repo), s[0], s[1])["verdict"] == "allow"


def test_e2e_list_unparseable_in_tree_rejected(tmp_path):
    """(-) сквозной: испорченный список в дереве, отказ закрыто."""
    repo, s = _repo_steps(tmp_path, "bad", [
        {"write": {LIST: "мусор [x]\n", "docs/a.md": "1\n"}},
        {"write": {"docs/a.md": "2\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"
    assert "непонятен" in out["reason"]


def test_e2e_adoption_requires_mark_for_same_pr_edits(tmp_path):
    """(-) сквозной: защита из новой версии списка действует сразу, в том же PR."""
    repo, s = _repo_steps(tmp_path, "adopt", [
        {"write": {".github/workflows/ci.yml": "on: push\n",
                   "docs/a.md": "1\n"}},
        {"write": {LIST: MIN_LIST, ".github/workflows/ci.yml": "on: push\nbranches: [main]\n"}},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"
    assert "без отметки владельца" in out["reason"]
    assert pg.guard_ci(str(repo), s[0], s[1], "владелец")["verdict"] == "allow"


def test_e2e_unknown_sha_rejected(tmp_path):
    repo, s = _repo_steps(tmp_path, "sha", [{"write": {"docs/a.md": "1\n"}}])
    out = pg.guard_ci(str(repo), s[0], "0" * 40)
    assert out["verdict"] == "reject"
    assert "сборщик" in out["reason"]


def test_e2e_not_a_repository_rejected(tmp_path):
    empty = tmp_path / "notrepo"
    empty.mkdir()
    out = pg.guard_ci(str(empty), "a" * 40, "b" * 40)
    assert out["verdict"] == "reject"


def test_e2e_empty_diff_different_sha_rejected(tmp_path):
    repo, s = _repo_steps(tmp_path, "empty", [
        {"write": {"docs/a.md": "1\n"}},
        {"empty": True},
    ])
    out = pg.guard_ci(str(repo), s[0], s[1])
    assert out["verdict"] == "reject"
    assert "пустой diff" in out["reason"]


def test_collector_keeps_both_rename_paths(tmp_path):
    """(+) сборщик отдаёт старый и новый путь переименования."""
    repo, s = _repo_steps(tmp_path, "coll", [
        {"write": {"docs/a.md": "текст\n"}},
        {"rename": [("docs/a.md", "docs/b.md")]},
    ])
    edits = pg.collect_edits(str(repo), s[0], s[1])
    assert [(e[0], e[1]) for e in edits] == [("docs/a.md", "docs/b.md")]
    assert edits[0][2] == "текст\n" and edits[0][3] == "текст\n"


def test_cli_repo_mode_rejects(tmp_path):
    """(-) рабочий вход команды: репозиторий и два SHA."""
    repo, s = _repo_steps(tmp_path, "cli", [
        {"write": {LIST: MIN_LIST, ".github/workflows/ci.yml": "on: push\n"}},
        {"write": {".github/workflows/ci.yml": "on: push\nbranches: [main]\n"}},
    ])
    p = _cli("--repo", str(repo), "--base", s[0], "--head", s[1])
    assert p.returncode == 2, p.stdout
    assert json.loads(p.stdout)["verdict"] == "reject"
