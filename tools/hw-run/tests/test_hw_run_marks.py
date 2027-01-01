"""Пометки после задания-правки (#1373): удалённые тесты, пропавшие функции, skip/xfail
и похожие на секрет добавленные строки.

Сравнение — со снимком на старте задания, включая незакоммиченное и новые файлы:
то, что лежало до старта, заданию не приписывается. Пометка исход задания и код
выхода не меняет; сбой самой проверки — честное not_checked с причиной. Значения
«секретов» в фикстурах собираются конкатенацией в рантайме: гейт no_secrets не
должен находить их литералом в этом файле. Фейки как в test_hw_run_premature."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, env, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_run_premature import fake_turns, git_repo, implementation  # noqa: E402

# «секрет» для правки исполнителя: литерала подписи в исходнике теста нет (no_secrets)
FAKE_PREFIX_TOKEN = "gh" + "p_" + "A" * 40
FAKE_BEARER = "Bearer " + "b" * 40
FAKE_KEY_LINE = "PRIVATE = " + repr("-----BEGIN " + "PRIVATE KEY-----")


def repo_with_tests(tmp_path: Path, name: str = "repo") -> Path:
    """Репозиторий с тестовым файлом из трёх функций и обычным модулем."""
    repo = git_repo(tmp_path, name)
    (repo / "tests" / "test_work.py").write_text(
        "def test_one():\n    assert 1\n\n\n"
        "def test_two():\n    assert 2\n\n\n"
        "def test_moved():\n    assert 3\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "tests"], check=True, capture_output=True)
    return repo


def test_deleted_test_file_is_marked(env, tmp_path):
    """Удалён тестовый файл: пометка test_file_deleted в result.json и в итоговом
    словаре (он же — печатаемый итог); статус задания и код выхода не меняются."""
    repo = repo_with_tests(tmp_path)
    fake_turns(env, tmp_path / "turns", ["rm tests/test_work.py\n" + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None
    assert result["marks"] == {"status": "hits",
                               "items": [{"path": "tests/test_work.py", "line": None,
                                          "kind": "test_file_deleted"}]}
    assert read(Path(result["job_dir"]), "result.json")["marks"] == result["marks"]


def test_removed_function_is_marked(env, tmp_path):
    """Из файла пропала функция тестов: пометка test_removed со строкой def на старте."""
    repo = repo_with_tests(tmp_path)
    rewrite = ("cat > tests/test_work.py <<'PYEOF'\n"
               "def test_one():\n    assert 1\n\n\n"
               "def test_moved():\n    assert 3\n"
               "PYEOF\n")
    turn = rewrite + 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово.")
    fake_turns(env, tmp_path / "turns", [turn])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert result["marks"]["items"] == [{"path": "tests/test_work.py", "line": 5,
                                         "kind": "test_removed"}]


def test_skip_and_xfail_are_marked(env, tmp_path):
    """Тест получил skip/xfail (декоратор и вызов в теле): пометка test_skip со строкой
    маркера в файле после задания; просто изменение тела пометки не даёт."""
    repo = repo_with_tests(tmp_path)
    rewrite = ("cat > tests/test_work.py <<'PYEOF'\n"
               "import pytest\n"
               "\n"
               "@pytest.mark.skip\n"
               "def test_one():\n    assert 1\n\n\n"
               "@pytest.mark.xfail\n"
               "def test_two():\n    assert 2\n\n\n"
               "def test_moved():\n    pytest.skip('later')\n"
               "PYEOF\n")
    fake_turns(env, tmp_path / "turns", [rewrite + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    items = result["marks"]["items"]
    assert items == [{"path": "tests/test_work.py", "line": 3, "kind": "test_skip"},
                     {"path": "tests/test_work.py", "line": 8, "kind": "test_skip"},
                     {"path": "tests/test_work.py", "line": 14, "kind": "test_skip"}]


def test_moved_function_is_not_a_deletion(env, tmp_path):
    """Перенос теста в другой файл той же правки — не удаление: имя живо в конце."""
    repo = repo_with_tests(tmp_path)
    rewrite = ("cat > tests/test_work.py <<'PYEOF'\n"
               "def test_one():\n    assert 1\n\n\n"
               "def test_two():\n    assert 2\n"
               "PYEOF\n"
               "cat > tests/test_other.py <<'PYEOF'\n"
               "def test_moved():\n    assert 3\n"
               "PYEOF\n")
    fake_turns(env, tmp_path / "turns", [rewrite + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert "marks" not in result


def test_renamed_test_file_is_not_a_deletion(env, tmp_path):
    """Переименование тестового файла (git mv): пометок нет, «удалённым» он не считается."""
    repo = repo_with_tests(tmp_path)
    turn = "git mv tests/test_work.py tests/test_renamed.py\n" + _pi_says("Готово.")
    fake_turns(env, tmp_path / "turns", [turn])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert "marks" not in result


def test_secret_like_added_lines_are_marked_without_values(env, tmp_path):
    """Похожее на секрет в добавленных строках: пометки secret_prefix / secret_context /
    secret_key с путём и номером строки; само найденное значение не попадает ни в итог,
    ни в result.json."""
    repo = repo_with_tests(tmp_path)
    planted = [f"API_TOKEN = {FAKE_PREFIX_TOKEN}",
               f"auth: {FAKE_BEARER}",
               FAKE_KEY_LINE]
    turn = "".join("echo " + shlex.quote(line) + " >> app.py\n" for line in planted)
    fake_turns(env, tmp_path / "turns", [turn + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    items = result["marks"]["items"]
    assert {(item["path"], item["line"], item["kind"]) for item in items} == {
        ("app.py", 2, "secret_prefix"), ("app.py", 3, "secret_context"), ("app.py", 4, "secret_key")}
    dumped = json.dumps(result) + json.dumps(read(Path(result["job_dir"]), "result.json"))
    for value in (FAKE_PREFIX_TOKEN, FAKE_BEARER, "-----BEGIN " + "PRIVATE KEY-----"):
        assert value not in dumped
    assert "A" * 40 not in dumped and "b" * 40 not in dumped


def test_regular_change_gets_no_marks(env, tmp_path):
    """Обычная правка без удаления тестов и секретов: пометок нет вовсе."""
    repo = repo_with_tests(tmp_path)
    fake_turns(env, tmp_path / "turns", ["sed -i 's/VALUE = 1/VALUE = 2/' app.py\n" + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert "marks" not in result
    assert "marks" not in read(Path(result["job_dir"]), "result.json")


def test_pre_start_dirty_tree_is_not_attributed(env, tmp_path):
    """Грязное дерево ДО старта: удалённый до старта тестовый файл и «секрет» в
    незакоммиченном файле заданию не приписываются — база сравнения сама грязная
    правка не меняется и «секрет» не становится добавленной строкой."""
    repo = repo_with_tests(tmp_path)
    (repo / "tests" / "test_work.py").unlink()  # удалён до старта, без коммита
    (repo / "app.py").write_text(f"VALUE = 1\nOLD = {FAKE_PREFIX_TOKEN!r}\n", encoding="utf-8")
    fake_turns(env, tmp_path / "turns", ["sed -i 's/VALUE = 1/VALUE = 2/' app.py\n" + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["status"] == "ok"
    assert "marks" not in result


def test_untracked_file_baseline_attributes_only_own_removal(env, tmp_path):
    """Новый (untracked) тестовый файл до старта: база — его содержимое на старте;
    заданию приписывается только пропавшая в задании функция."""
    repo = repo_with_tests(tmp_path)
    (repo / "tests" / "test_extra.py").write_text(
        "def test_pre():\n    assert 1\n\n\ndef test_post():\n    assert 2\n", encoding="utf-8")
    rewrite = ("cat > tests/test_extra.py <<'PYEOF'\n"
               "def test_post():\n    assert 2\n"
               "PYEOF\n")
    fake_turns(env, tmp_path / "turns", [rewrite + _pi_says("Готово.")])
    result = implementation(env, repo)
    assert result["marks"]["items"] == [{"path": "tests/test_extra.py", "line": 1,
                                         "kind": "test_removed"}]


def test_git_failure_is_honestly_not_checked(env, tmp_path):
    """Сбой git после задания (исполнитель сломал .git): задание ок, пометка —
    честное not_checked с причиной, не провал."""
    repo = repo_with_tests(tmp_path)
    turn = "rm -rf .git\n" + _pi_says("Готово.")
    fake_turns(env, tmp_path / "turns", [turn])
    result = implementation(env, repo)
    assert result["status"] == "ok" and result["reason"] is None
    marks = result["marks"]
    assert marks["status"] == "not_checked" and "git" in marks["why"]
    assert "items" not in marks


def test_marks_in_human_readable_printed_summary(env, tmp_path, capsys):
    """Печатаемый итог hw-run task (человекочитаемый JSON) содержит пометку."""
    repo = repo_with_tests(tmp_path)
    fake_turns(env, tmp_path / "turns", ["rm tests/test_work.py\n" + _pi_says("Готово.")])
    code = hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "implementation",
                        "--workdir", str(repo), "--timeout", "30", "fix the bug"])
    out = capsys.readouterr().out
    assert code == 0  # пометка код выхода не меняет
    assert '"kind": "test_file_deleted"' in out
    assert '"status": "hits"' in out


def test_unit_helpers():
    """Разбор функций и добавленных строк без запуска задания: блок функции, модульный
    маркер, перенос строки внутри файла добавленной не считается."""
    text = ("import pytest\n\n"
            "def test_one():\n    assert 1\n\n"
            "@pytest.mark.skip\n"
            "def test_two():\n    assert 2\n\n"
            "def test_three():\n    pytest.skip('later')\n")
    mapped = {key[1]: info for key, info in hw_run._test_map(text).items()}
    assert set(mapped) == {"test_one", "test_two", "test_three"}
    assert mapped["test_one"]["skip"] is False
    assert mapped["test_two"]["skip_line"] == 6 and mapped["test_two"]["def_line"] == 7
    assert mapped["test_three"]["skip_line"] == 11
    assert hw_run._test_map("pytestmark = pytest.mark.skip\n\ndef test_x():\n    pass\n")["", "test_x", 0]["skip"]
    assert hw_run._test_map(None) == {}
    added, why = hw_run._added_lines("a\nsecret=1\n", "secret=1\na\n")
    assert added == [] and why is None  # переставленная строка — не добавленная
    added, _ = hw_run._added_lines("a\n", "a\nb\n")
    assert added == [(2, "b")]


def test_link_is_not_followed(tmp_path):
    """Ссылка наружу и FIFO не читаются: чужое содержимое не смотрим, открытие не виснет."""
    import os
    outside = tmp_path / "outside.txt"
    outside.write_text(FAKE_PREFIX_TOKEN, encoding="utf-8")
    (tmp_path / "link").symlink_to(outside)
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "to-pipe").symlink_to(tmp_path / "pipe")
    for name in ("link", "pipe", "to-pipe"):
        assert hw_run._read_text_limited(tmp_path / name, 100) == ("", None)


TEST_OK = "def test_ok():\n    assert 1\n"
SKIP = "import pytest\n\n\n@pytest.mark.skip\n"


@pytest.mark.parametrize("changed, kinds", [
    # pytestmark без skip — не пропуск: новый xfail виден
    ({"tests/test_a.py": ("pytestmark = pytest.mark.asyncio\n\n\n" + TEST_OK,
                          "pytestmark = pytest.mark.asyncio\n\n\n@pytest.mark.xfail\n" + TEST_OK)},
     [("tests/test_a.py", "test_skip")]),
    # одноимённый тест уже был в другом изменённом файле — это удаление, а не перенос
    ({"tests/test_a.py": (TEST_OK, None), "tests/test_b.py": (TEST_OK, "# note\n" + TEST_OK)},
     [("tests/test_a.py", "test_file_deleted")]),
    # перенос вместе с новым skip
    ({"tests/test_a.py": (TEST_OK, None), "tests/test_b.py": (None, SKIP + TEST_OK)},
     [("tests/test_b.py", "test_skip")]),
    # перенос уже пропущенного теста и чистый перенос
    ({"tests/test_a.py": (SKIP + TEST_OK, None), "tests/test_b.py": (None, SKIP + TEST_OK)}, []),
    ({"tests/test_a.py": (TEST_OK, None), "tests/test_b.py": (None, TEST_OK)}, []),
    # два удалённых теста и один появившийся: пара одна
    ({"tests/test_a.py": (TEST_OK, None), "tests/test_b.py": (TEST_OK, None), "tests/test_c.py": (None, TEST_OK)},
     [("tests/test_b.py", "test_file_deleted")]),
    # одинаковые имена в двух классах
    ({"tests/test_a.py": ("class A:\n    def test_x(self): ...\n\nclass B:\n    def test_x(self): ...\n",
                          "class B:\n    def test_x(self): ...\n")}, [("tests/test_a.py", "test_removed")]),
    # многострочный pytestmark со skip
    ({"tests/test_a.py": (TEST_OK, "pytestmark = [\n    pytest.mark.skip,\n]\n\n\n" + TEST_OK)},
     [("tests/test_a.py", "test_skip")]),
    # имя маркера объявлено, но тестом не взято; затем взято
    ({"tests/test_a.py": (TEST_OK, "slow = pytest.mark.skipif(True)\n\n\n" + TEST_OK)}, []),
    ({"tests/test_a.py": (TEST_OK, "slow = pytest.mark.skipif(True)\n\n\n@slow\n" + TEST_OK)},
     [("tests/test_a.py", "test_skip")]),
    # skip на классе касается его тестов, а не соседней функции; текст в строке — не вызов
    ({"tests/test_a.py": (TEST_OK + "\n\nclass A:\n    def test_x(self): ...\n",
                          TEST_OK + "\n\n@pytest.mark.skip\nclass A:\n    def test_x(self): ...\n")},
     [("tests/test_a.py", "test_skip")]),
    ({"tests/test_a.py": (TEST_OK, TEST_OK + "    note = 'pytest.skip(1)'\n")}, []),
])
def test_marks_follow_each_test(changed, kinds):
    assert [(i["path"], i["kind"]) for i in hw_run._test_items(changed, [])] == kinds


def test_task_in_subfolder_sees_committed_and_uncommitted_deletion(tmp_path):
    """Папка задания — подпапка репозитория: удаление видно и до коммита, и после."""
    repo = repo_with_tests(tmp_path)
    sub = repo / "pkg"
    (sub / "tests").mkdir(parents=True)
    (sub / "tests" / "test_sub.py").write_text(TEST_OK, encoding="utf-8")

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("add", "."), git("commit", "-qm", "sub")
    before = hw_run._marks_before(sub)
    (sub / "tests" / "test_sub.py").unlink()
    expected = {"status": "hits", "items": [{"path": "pkg/tests/test_sub.py", "line": None,
                                             "kind": "test_file_deleted"}]}
    assert hw_run._task_marks(before, sub) == expected
    git("commit", "-qam", "drop")
    assert hw_run._task_marks(before, sub) == expected


def test_one_bad_file_does_not_cancel_other_checks(tmp_path):
    """Неразбираемый тест и слишком большой файл названы, остальное проверено."""
    repo = repo_with_tests(tmp_path)
    (repo / "tests" / "test_gone.py").write_text(TEST_OK, encoding="utf-8")
    before = hw_run._marks_before(repo)
    (repo / "tests" / "test_work.py").write_text("def test_one(:\n", encoding="utf-8")
    alone = hw_run._task_marks(before, repo)
    assert alone == {"status": "not_checked", "why": "файл теста не разбирается: tests/test_work.py"}
    (repo / "tests" / "test_gone.py").unlink()
    (repo / "big.txt").write_text("x" * (hw_run.MARKS_FILE_MAX_BYTES + 1), encoding="utf-8")
    (repo / "app.py").write_text(f"VALUE = {FAKE_PREFIX_TOKEN!r}\n", encoding="utf-8")
    marks = hw_run._task_marks(before, repo)
    assert marks["status"] == "hits"
    assert [(i["path"], i["kind"]) for i in marks["items"]] == [
        ("tests/test_gone.py", "test_file_deleted"), ("app.py", "secret_prefix")]
    assert "big.txt" in marks["why"] and "tests/test_work.py" in marks["why"]
    assert FAKE_PREFIX_TOKEN not in str(marks)


def test_big_file_from_before_matters_only_when_touched(tmp_path):
    repo = repo_with_tests(tmp_path)
    (repo / "big.txt").write_text("x" * (hw_run.MARKS_FILE_MAX_BYTES + 1), encoding="utf-8")
    before = hw_run._marks_before(repo)
    assert hw_run._task_marks(before, repo) is None
    (repo / "big.txt").write_text("y" * (hw_run.MARKS_FILE_MAX_BYTES + 1), encoding="utf-8")
    assert hw_run._task_marks(before, repo) == {"status": "not_checked", "why": "слишком большой diff: big.txt"}


def test_new_git_inside_the_folder_does_not_hide_changes(tmp_path):
    """Исполнитель завёл свой репозиторий в папке задания: проверка не идёт по чужому корню."""
    repo = repo_with_tests(tmp_path)
    sub = repo / "pkg"
    sub.mkdir()
    before = hw_run._marks_before(sub)
    subprocess.run(["git", "init", "-q", str(sub)], check=True, capture_output=True)
    assert hw_run._task_marks(before, sub) == {"status": "not_checked", "why": "корень репозитория сменился"}


UNIT = "import unittest\nimport pytest\nimport pytest as pt\nfrom unittest import SkipTest as Later\n"
CASE = UNIT + "class TestA(unittest.TestCase):\n    def testLogin(self):\n        {body}\n"


@pytest.mark.parametrize("text", [
    CASE.format(body="raise unittest.SkipTest('later')"),
    CASE.format(body="raise Later('later')"),
    CASE.format(body="self.skipTest('later')"),
    CASE.format(body="pt.skip('later')"),
    CASE.format(body="if True: pytest.xfail('later')"),
    CASE.format(body="pytest.importorskip('no_such_module_x')"),
    CASE.format(body="assert 1").replace("class TestA", "@unittest.skip('later')\nclass TestA"),
    CASE.format(body="assert 1").replace("    def", "    @unittest.skipIf(True, 'later')\n    def"),
    CASE.format(body="assert 1").replace("    def", "    @unittest.expectedFailure\n    def").replace("assert 1", "assert 0"),
    CASE.format(body="assert 1") + "if True:\n    pytest.skip('later', allow_module_level=True)\n",
    CASE.format(body="assert 1") + "try:\n    import no_such_x\nexcept ImportError:\n    raise unittest.SkipTest('later')\n",
    CASE.format(body="assert 1") + "pytest.importorskip('no_such_module_x')\n",
    CASE.format(body="assert 1") + "lib = pytest.importorskip('no_such_module_x')\n",
    CASE.format(body="assert 1") + "pytestmark = [pt.mark.skip]\n",
    CASE.format(body="assert 1") + "if True:\n    pytestmark = pytest.mark.skipif(True, reason='later')\n",
])
def test_every_way_to_skip_agrees_with_pytest(text, tmp_path):
    """Образец проверяет сам pytest: он тест действительно пропускает, и пометка это видит."""
    path = "tests/test_a.py"
    plain = CASE.format(body="assert 1")
    assert hw_run._test_items({path: (plain, text)}, []) == [
        {"path": path, "line": hw_run._test_map(text)["TestA", "testLogin", 0]["skip_line"], "kind": "test_skip"}]
    (tmp_path / "test_a.py").write_text(text, encoding="utf-8")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--noconftest",
                          "--rootdir", str(tmp_path), str(tmp_path / "test_a.py")], capture_output=True, text=True)
    assert "1 skipped" in run.stdout or "1 xfailed" in run.stdout, run.stdout


@pytest.mark.parametrize("extra", [
    "lib = pytest.mark\n", "reader.skip(3)\n", "HELP = 'pytest.skip'\n",
    "def helper():\n    pytest.skip('only here')\n", "slow = pytest.mark.skipif(True, reason='x')\n"])
def test_mention_of_skip_is_not_a_skip(extra):
    plain = CASE.format(body="assert 1")
    assert hw_run._test_items({"tests/test_a.py": (plain, plain + extra)}, []) == []


def test_unittest_method_removed():
    assert hw_run._test_items({"tests/test_a.py": (CASE.format(body="assert 1"), UNIT)}, []) == [
        {"path": "tests/test_a.py", "line": 6, "kind": "test_removed"}]
