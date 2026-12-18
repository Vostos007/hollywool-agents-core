"""gh_ledger_redact: чистый разбор слов команды gh; примеры синтетические, сети нет."""
import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import gh_ledger_redact as r  # noqa: E402


# --- модуль автономен: кроме re ничего не импортирует -------------------------

def test_module_is_self_contained():
    src = (ROOT / "tools" / "gh_ledger_redact.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods.append(node.module or "")
    assert set(mods) <= {"re", "__future__"}


# --- strip_query / api_method_word ---------------------------------------------

@pytest.mark.parametrize("word,expected", [
    ("plain", "plain"), ("/x?q=1", "/x"), ("/x#frag", "/x"), ("/x?secret#f", "/x"),
    ("", ""), ("?only", ""), ("#only", ""),
])
def test_strip_query(word, expected):
    assert r.strip_query(word) == expected


def test_api_method_word_whitelist():
    assert r.api_method_word("get") == "GET"      # верхний регистр из списка
    assert r.api_method_word("PATCH") == "PATCH"
    assert r.api_method_word("TRACE") == "<?>"    # вне белого списка — заглушка
    assert r.api_method_word("") == "<?>"


# --- normalize_api_path: значения не пишутся никогда ---------------------------

def test_normalize_api_path_repos_collapses_owner_name():
    assert r.normalize_api_path("/repos/secret-owner/secret-repo/pulls") == \
        "/repos/:o/:r/pulls"


def test_normalize_api_path_masks_numbers_and_shas():
    assert r.normalize_api_path("/pulls/42/comments/7") == "/pulls/:n/comments/:n"
    assert r.normalize_api_path("/releases/abc1234") == "/releases/:sha"
    assert r.normalize_api_path("/releases/abc123") == "/releases/abc123"  # короче 7
    assert r.normalize_api_path("/RUNS/ABCDEF0123") == "/RUNS/:sha"


def test_normalize_api_path_strips_query_and_fragment():
    assert r.normalize_api_path("/repos/o/n?token=x#frag") == "/repos/:o/:r"


# --- api_words: метод и путь, значения флагов не пишутся -----------------------

def test_api_words_plain_method_and_path():
    assert r.api_words(["api", "GET", "/repos/o/n"]) == ["api", "GET", "/repos/:o/:r"]


def test_api_words_lower_case_positional_method():
    assert r.api_words(["api", "delete", "repos/o/n"]) == ["api", "DELETE", "repos/:o/:r"]


def test_api_words_method_flag_separate_value():
    assert r.api_words(["api", "--method", "DELETE", "/x"]) == ["api", "DELETE", "/x"]


def test_api_words_method_flag_glued_value():
    assert r.api_words(["api", "--method=TRACE", "/x"]) == ["api", "<?>", "/x"]


def test_api_words_short_cluster_glued_method():
    assert r.api_words(["api", "-XPOST", "repos/a/b"]) == ["api", "POST", "repos/:o/:r"]


def test_api_words_cluster_value_flag_eats_next_word():
    # -q со значением '.x' — значение в журнал не попадает, путь после него пишется
    assert r.api_words(["api", "-q", ".data", "/repos/o/n"]) == \
        ["api", "GET", "/repos/:o/:r"]


def test_api_words_body_flag_defaults_to_post():
    assert r.api_words(["api", "-f", "name=x", "/repos/o/n"]) == \
        ["api", "POST", "/repos/:o/:r"]
    # -F сожрал склеенное значение, а «k=v» не прошёл барьер пути — заглушка
    assert r.api_words(["api", "-Fi", "k=v"]) == ["api", "POST", "<?>"]


def test_api_words_bool_long_flags_keep_parsing():
    assert r.api_words(["api", "--paginate", "--slurp", "/repos/o/n"]) == \
        ["api", "GET", "/repos/:o/:r"]


def test_api_words_unknown_long_flag_is_value_flag():
    # неизвестный длинный без «=» ест следующее слово — путь теряется, не значение
    assert r.api_words(["api", "--future-flag", "value"]) == ["api"]


def test_api_words_dashdash_skipped():
    assert r.api_words(["api", "--", "/repos/o/n"]) == ["api", "GET", "/repos/:o/:r"]


def test_api_words_unsafe_positional_becomes_stub():
    assert r.api_words(["api", "path with space"]) == ["api", "GET", "<?>"]


def test_api_words_no_path():
    assert r.api_words(["api"]) == ["api"]


# --- redact_cmd: два слова команды, глобальные флаги пропущены ------------------

def test_redact_cmd_two_known_words():
    assert r.redact_cmd(["pr", "checks"]) == "pr checks"
    assert r.redact_cmd(["run", "list", "--limit", "5"]) == "run list"


def test_redact_cmd_skips_global_repo_flag():
    assert r.redact_cmd(["-R", "own/nm", "pr", "checks"]) == "pr checks"
    assert r.redact_cmd(["--repo=own/nm", "run", "watch"]) == "run watch"
    assert r.redact_cmd(["--hostname", "ex.com", "status"]) == "status"


def test_redact_cmd_unknown_second_word():
    assert r.redact_cmd(["my-ext", "secret-cmd", "x"]) == "my-ext <?>"
    assert r.redact_cmd(["pr", "unknown-sub"]) == "pr <?>"


def test_redact_cmd_dashdash_stops_global_scan():
    # «--» заканчивает просмотр глобальных флагов; -R после него не съедается,
    # но и слов команды он не даёт (оба начинаются с «-»)
    assert r.redact_cmd(["--", "-R", "a/b"]) == ""
    # слова после «--» — обычные аргументы команды
    assert r.redact_cmd(["--", "pr", "checks"]) == "pr checks"


def test_redact_cmd_api_delegates():
    assert r.redact_cmd(["api", "GET", "/repos/o/n/actions/runs/1234567"]) == \
        "api GET /repos/:o/:r/actions/runs/:n"


def test_redact_cmd_non_string_args_ignored():
    assert r.redact_cmd(["pr", None, 42, "checks"]) == "pr checks"


# --- _repo_value / _basename_if_repo --------------------------------------------

def test_repo_value_forms():
    assert r._repo_value(["-R", "o/n"], 0) == ("o/n", 2)
    assert r._repo_value(["--repo", "o/n"], 0) == ("o/n", 2)
    assert r._repo_value(["--repo=o/n"], 0) == ("o/n", 1)
    assert r._repo_value(["pr"], 0) == (None, 0)
    assert r._repo_value(["-R"], 0) == (None, 2)  # значения нет


def test_basename_if_repo():
    assert r._basename_if_repo("owner/repo") == "repo"
    assert r._basename_if_repo("a/b/c") == "<?>"  # «/» в имени — не owner/name
    assert r._basename_if_repo("not-a-repo") == "<?>"
    assert r._basename_if_repo("") is None
    assert r._basename_if_repo(None) is None


# --- redact_repo_flag: настоящий флаг, не значение соседнего ---------------------

def test_repo_flag_global_position():
    assert r.redact_repo_flag(["-R", "own/nm", "pr", "checks"]) == "nm"
    assert r.redact_repo_flag(["--repo=own/nm", "issue", "list"]) == "nm"


def test_repo_flag_subcommand_position():
    assert r.redact_repo_flag(["pr", "checks", "--repo", "own/nm"]) == "nm"
    assert r.redact_repo_flag(["run", "watch", "-R", "own/nm"]) == "nm"


def test_repo_flag_after_value_eating_flag_not_trusted():
    # --jq без «=» мог съесть «--repo» своим значением — не пишем ничего
    assert r.redact_repo_flag(["pr", "--jq", "--repo", "own/nm"]) is None


def test_repo_flag_api_and_dashdash():
    assert r.redact_repo_flag(["api", "--repo", "own/nm", "/x"]) is None
    assert r.redact_repo_flag(["--", "-R", "own/nm"]) is None
    assert r.redact_repo_flag(["pr", "--", "--repo", "own/nm"]) is None


def test_repo_flag_none_and_stub():
    assert r.redact_repo_flag(["status"]) is None
    assert r.redact_repo_flag(["-R", "not-a-repo"]) == "<?>"
