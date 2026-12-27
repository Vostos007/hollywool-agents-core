"""test_select: по изменённым файлам выбирает тесты, которых они касаются; непонятное — полный набор.

Карта строится и проверяется на синтетическом дереве в tmp_path; командная строка
(--path, --base) и наблюдение полного прогона — на временном git-репозитории.
Исходники внутри тестов селектор только читает, они не исполняются.
"""
import importlib.util
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("test_select", ROOT / "tools" / "test_select.py")
test_select = importlib.util.module_from_spec(_SPEC)
sys.modules["test_select"] = test_select  # run_tests.py импортирует модуль с этим именем
_SPEC.loader.exec_module(test_select)
RUN_TESTS = ROOT / ".github" / "checks" / "run_tests.py"
OBSERVE = ROOT / ".github" / "checks" / "observe_test_select.py"  # необязательный шаг наблюдения
_OBS = importlib.util.spec_from_file_location("observe_test_select", OBSERVE)
observe = importlib.util.module_from_spec(_OBS)
_OBS.loader.exec_module(observe)  # имена переменных скрипта; сам скрипт тесты гоняют runpy и подпроцессом

TREE = {
    "tests/conftest.py": "import sys\n",
    "tests/helper_a.py": "import orchestration.mod\n\n\ndef load():\n    return orchestration.mod.value()\n",
    "tests/test_a.py": "from helper_a import load\n\n\ndef test_value():\n    assert load() == 1\n",
    "orchestration/mod.py": "from orchestration.deep import leaf\n\n\ndef value():\n    return leaf.VALUE\n",
    "orchestration/deep/__init__.py": "from . import leaf\n",
    "orchestration/deep/leaf.py": "import os\n\nVALUE = 1\n",
    "tools/lib.py": "def hi():\n    return 'hi'\n",
    "tests/test_b.py": (
        "import sys\nfrom pathlib import Path\n\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(ROOT / 'tools'))\nimport lib\n\n\n"
        "def test_data():\n    return (ROOT / 'data' / 'x.json').read_text()\n"
    ),
    "data/x.json": "{}\n",
    "hooks/hook_one.py": "print('hook')\n",
    "tests/test_hooks.py": (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_hooks():\n    return sorted((ROOT / 'hooks').glob('*.py'))\n"
    ),
    "docs/notes.md": "# notes\n",
}


def _write(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path):
    _write(tmp_path, TREE)
    return tmp_path


def build(repo, extra=None):
    """Карта синтетического дерева; extra — дополнительные файлы (пишутся на диск)."""
    extra = extra or {}
    _write(repo, extra)
    return test_select.Graph.build(repo, [*TREE, *extra])


def test_module_change_selects_importing_test_transitively(repo):
    sel = build(repo).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py"]
    assert sel.reason == {"tests/test_a.py": [
        "tests/test_a.py → tests/helper_a.py → orchestration/mod.py → orchestration/deep/leaf.py"]}


def test_changed_test_selects_itself(repo):
    sel = build(repo).select(["tests/test_b.py"])
    assert sel.selected == ["tests/test_b.py"] and sel.reason == {"tests/test_b.py": ["изменён сам"]}
    assert sel.total == 3


def test_data_file_by_literal_path_selects_its_reader(repo):
    sel = build(repo).select(["data/x.json"])
    assert sel.full is False and sel.selected == ["tests/test_b.py"]


def test_unknown_file_outside_the_map_is_full(repo):
    sel = build(repo).select(["docs/notes.md"])
    assert sel.full is True and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]
    assert sel.why_full == ["docs/notes.md: файл вне карты — его не читает ни один тест"]


def test_python_module_nobody_touches_selects_nothing(repo):
    sel = build(repo, {"tools/orphan.py": "X = 1\n"}).select(["tools/orphan.py"])
    assert sel.full is False and sel.selected == []


def test_file_read_only_by_code_no_test_reaches_is_not_full(repo):
    """Файл известен карте (его читает модуль репозитория), но до модуля тестам дела нет."""
    extra = {
        "tools/loader.py": "from pathlib import Path\n\nDATA = Path(__file__).resolve().parents[1] / 'data' / 'u.json'\n",
        "data/u.json": "{}\n",
    }
    sel = build(repo, extra).select(["data/u.json"])
    assert sel.full is False and sel.selected == []


def test_directory_glob_selects_test_for_python_file_nobody_imports(repo):
    sel = build(repo).select(["hooks/hook_one.py"])
    assert sel.full is False and sel.selected == ["tests/test_hooks.py"]


@pytest.mark.parametrize("path", [
    "tests/conftest.py", "pytest.ini", "pyproject.toml", "manifest.yaml",
    "manifest.private.yaml",
    "orchestration/ci_classes.txt", ".github/workflows/ci.yml", ".github/checks/run_tests.py",
    "tests/__init__.py",
])
def test_files_that_change_the_whole_run_are_full(repo, path):
    sel = build(repo, {path: ""}).select([path])
    assert sel.full is True and sel.why_full == [f"{path}: меняет запуск или проверки всего набора"]


@pytest.mark.parametrize("status,path,why", [
    ("D", "orchestration/mod.py", "orchestration/mod.py: файл удалён"),
    ("A", "tools/new_module.py", "tools/new_module.py: файла нет в репозитории"),
])
def test_deleted_or_absent_file_is_full(repo, status, path, why):
    sel = build(repo).select([(status, path)])
    assert sel.full is True and sel.why_full == [why]


def test_relative_import_resolves_inside_package(repo):
    sel = build(repo).select(["orchestration/deep/__init__.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py"]


def test_plain_conftest_fixture_touches_only_tests_that_name_it(repo):
    extra = {
        "tests/conftest.py": (
            "import pytest\n\n\ndef helper():\n    return 0\n\n\ndef plain(fn):\n    return fn\n\n\n"
            "@pytest.fixture()\ndef heavy():\n    import orchestration.deep.leaf\n    return 1\n\n\n"
            "@plain\n@pytest.fixture()\ndef wrapped():\n    import orchestration.deep.leaf\n    return 3\n\n\n"
            "@pytest.fixture(name='alias')\ndef other():\n    import orchestration.deep.leaf\n    return 2\n"
        ),
        "tests/test_uses.py": "def test_x(light):\n    assert heavy or other\n",
        "tests/test_alias.py": "def test_y(alias):\n    return alias\n",
        "tests/test_plain.py": "def test_z():\n    assert 1\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_alias.py", "tests/test_uses.py"]


def test_autouse_fixture_touches_every_test_of_its_directory(repo):
    extra = {"tests/conftest.py": (
        "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef gate():\n    import orchestration.deep.leaf\n")}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]


CHAIN = (
    "import pytest\n\n\n@pytest.fixture()\ndef inner():\n    import orchestration.deep.leaf\n    return 1\n\n\n"
    "@pytest.fixture()\ndef outer(inner):\n    return inner + 1\n")


def test_fixture_of_a_fixture_reaches_the_test_that_names_only_the_outer_one(repo):
    """outer(inner), а inner читает изменённый модуль: тест просит только outer — цепочка доходит до модуля."""
    extra = {"tests/conftest.py": CHAIN, "tests/test_outer.py": "def test_x(outer):\n    assert outer == 2\n",
             "tests/test_plain.py": "def test_z():\n    assert 1\n"}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_outer.py"]
    assert sel.reason["tests/test_outer.py"] == [
        "tests/test_outer.py → tests/conftest.py::outer → tests/conftest.py::inner → orchestration/deep/leaf.py"]


def test_fixture_chain_crosses_conftest_levels_and_three_links(repo):
    """inner — в корневом conftest, mid и outer — в conftest каталога теста: pytest ищет фикстуру фикстуры
    от каталога теста вверх — корневая inner видна и через два звена."""
    extra = {
        "conftest.py": CHAIN.split("@pytest.fixture()\ndef outer")[0],
        "tests/conftest.py": (
            "import pytest\n\n\n@pytest.fixture()\ndef mid(inner):\n    return inner + 1\n\n\n"
            "@pytest.fixture()\ndef outer(mid):\n    return mid + 1\n"),
        "tests/test_outer.py": "def test_x(outer):\n    assert outer == 3\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_outer.py"]


ROOT_INNER = (
    "import pytest\n\n\n@pytest.fixture()\ndef inner():\n    import tools.lib\n    return 1\n\n\n")
SUB_INNER = (
    "import pytest\n\n\n@pytest.fixture()\ndef inner():\n    import orchestration.deep.leaf\n    return 1\n")


def test_fixture_dependency_is_resolved_from_the_directory_of_the_requesting_test(repo):
    """outer — в корневом conftest и просит inner; inner определена в tests/conftest и читает leaf.py. pytest
    ищет зависимости фикстуры от каталога ТЕСТА, а не от conftest самой фикстуры: тест зависит от leaf."""
    extra = {
        "conftest.py": ROOT_INNER.split("@pytest.fixture")[0] + (
            "@pytest.fixture()\ndef outer(inner):\n    return inner + 1\n"),
        "tests/conftest.py": SUB_INNER,
        "tests/test_outer.py": "def test_x(outer):\n    assert outer == 2\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_outer.py"]
    assert sel.reason["tests/test_outer.py"] == [
        "tests/test_outer.py → conftest.py::outer → tests/conftest.py::inner → orchestration/deep/leaf.py"]


def test_the_nearest_conftest_definition_wins_as_in_pytest(repo):
    """inner определена и в корне, и в conftest каталога теста: pytest берёт ближайшую. Тест каталога
    зависит от своей inner (leaf), а от корневой (tools/lib) — нет."""
    extra = {
        "conftest.py": ROOT_INNER,
        "tests/conftest.py": SUB_INNER,
        "tests/test_here.py": "def test_x(inner):\n    assert inner\n",
    }
    graph = build(repo, extra)
    leaf, lib = graph.select(["orchestration/deep/leaf.py"]), graph.select(["tools/lib.py"])
    assert leaf.selected == ["tests/test_a.py", "tests/test_here.py"]
    assert lib.selected == ["tests/test_b.py"]


OVERRIDE = "import pytest\n\n\n@pytest.fixture()\ndef inner(inner):\n    import {}\n    return inner + 1\n"


def test_overriding_fixture_that_requests_its_own_name_reaches_the_parent_fixture(repo):
    """def inner(inner) в conftest каталога теста: pytest исполняет так ближайшее определение выше по цепочке —
    корневую inner (сверено на pytest 9.1.1). Её импорты — зависимость теста. Раньше замыкание упиралось в само
    переопределение, и корневая inner в карту теста не попадала: изменение tools/lib.py тест не выбирало."""
    extra = {
        "conftest.py": ROOT_INNER,
        "tests/conftest.py": OVERRIDE.format("orchestration.deep.leaf"),
        "tests/test_here.py": "def test_x(inner):\n    assert inner == 2\n",
    }
    graph = build(repo, extra)
    assert graph.select(["orchestration/deep/leaf.py"]).selected == ["tests/test_a.py", "tests/test_here.py"]
    lib = graph.select(["tools/lib.py"])
    assert lib.selected == ["tests/test_b.py", "tests/test_here.py"]
    assert lib.reason["tests/test_here.py"] == [
        "tests/test_here.py → tests/conftest.py::inner → conftest.py::inner → tools/lib.py"]


def test_each_override_requests_the_definition_right_above_its_own_conftest(repo):
    """inner определена в корне, в tools/ и в tools/tests, и каждое переопределение просит своё имя: pytest
    исполняет их снизу вверх по одному — tools/tests, tools, корень (сверено на pytest 9.1.1), а не ближайшее
    к тесту. Тест зависит от модулей всех трёх: пропускать своё определение мало — поиск продолжается
    выше conftest самого переопределения, иначе второе звено снова находит первое."""
    extra = {
        "conftest.py": ROOT_INNER,
        "tools/conftest.py": OVERRIDE.format("orchestration.deep.leaf"),
        "tools/tests/conftest.py": OVERRIDE.format("hooks.hook_one"),
        "tools/tests/test_here.py": "def test_x(inner):\n    assert inner == 3\n",
    }
    graph = build(repo, extra)
    for module in ("tools/lib.py", "orchestration/deep/leaf.py", "hooks/hook_one.py"):
        assert "tools/tests/test_here.py" in graph.select([module]).selected, module
    assert graph.select(["tools/lib.py"]).reason["tools/tests/test_here.py"] == [
        "tools/tests/test_here.py → tools/tests/conftest.py::inner → tools/conftest.py::inner → "
        "conftest.py::inner → tools/lib.py"]


def test_name_requested_while_a_same_named_fixture_runs_goes_one_level_up(repo):
    """inner(helper) в conftest каталога и там же helper(inner): пока inner исполняется, её помощник получает
    не ближайшую inner — та занята, — а корневую: pytest считает одноимённые по стеку (сверено на pytest 9.1.1).
    Поэтому тест зависит и от leaf.py (импортирует его переопределение), и от tools/lib.py (корневая inner)."""
    extra = {
        "conftest.py": ROOT_INNER,
        "tests/conftest.py": (
            "import pytest\n\n\n@pytest.fixture()\ndef helper(inner):\n    return inner + 1\n\n\n"
            "@pytest.fixture()\ndef inner(helper):\n    import orchestration.deep.leaf\n    return helper\n"),
        "tests/test_here.py": "def test_x(inner):\n    assert inner == 2\n",
    }
    graph = build(repo, extra)
    assert graph.select(["orchestration/deep/leaf.py"]).selected == ["tests/test_a.py", "tests/test_here.py"]
    assert graph.select(["tools/lib.py"]).reason["tests/test_here.py"] == [
        "tests/test_here.py → tests/conftest.py::inner → tests/conftest.py::helper → conftest.py::inner → "
        "tools/lib.py"]


def test_override_may_request_the_definition_it_hides_by_getfixturevalue(repo):
    """def inner(request): request.getfixturevalue('inner') — то же обращение к определению выше литералом
    (сверено на pytest 9.1.1)."""
    extra = {
        "conftest.py": ROOT_INNER,
        "tests/conftest.py": (
            "import pytest\n\n\n@pytest.fixture()\ndef inner(request):\n"
            "    import orchestration.deep.leaf\n    return request.getfixturevalue('inner') + 1\n"),
        "tests/test_here.py": "def test_x(inner):\n    assert inner == 2\n",
    }
    graph = build(repo, extra)
    assert graph.select(["tools/lib.py"]).selected == ["tests/test_b.py", "tests/test_here.py"]
    assert graph.select(["orchestration/deep/leaf.py"]).selected == ["tests/test_a.py", "tests/test_here.py"]


def test_autouse_fixture_of_the_root_conftest_gets_the_inner_nearest_to_the_test(repo):
    """autouse-фикстура корневого conftest просит inner: pytest ищет её от каталога каждого теста — тесты
    каталога со своей inner зависят от leaf, тесты другого каталога — от корневой inner (tools/lib)."""
    extra = {
        "conftest.py": ROOT_INNER + (
            "\n\n@pytest.fixture(autouse=True)\ndef gate(inner):\n    return inner\n"),
        "tests/conftest.py": SUB_INNER,
        "tests/test_here.py": "def test_x():\n    assert 1\n",
        "tools/tests/test_there.py": "def test_y():\n    assert 1\n",
    }
    graph = build(repo, extra)
    assert graph.select(["orchestration/deep/leaf.py"]).selected == [
        "tests/test_a.py", "tests/test_b.py", "tests/test_here.py", "tests/test_hooks.py"]
    assert graph.select(["tools/lib.py"]).selected == ["tests/test_b.py", "tools/tests/test_there.py"]


def test_shared_fixture_serves_each_test_directory_with_its_own_chain(repo):
    """outer в корне просит inner; tests/conftest её переопределяет. Тест каждого каталога получает свою
    цепочку: тест tests/ — через tests/conftest::inner (leaf), тест tools/tests — через корневую (tools/lib)."""
    extra = {
        "conftest.py": ROOT_INNER + "\n\n@pytest.fixture()\ndef outer(inner):\n    return inner + 1\n",
        "tests/conftest.py": SUB_INNER,
        "tests/test_outer.py": "def test_x(outer):\n    assert outer\n",
        "tools/tests/test_there.py": "def test_y(outer):\n    assert outer\n",
    }
    graph = build(repo, extra)
    assert graph.select(["orchestration/deep/leaf.py"]).selected == ["tests/test_a.py", "tests/test_outer.py"]
    assert graph.select(["tools/lib.py"]).selected == ["tests/test_b.py", "tools/tests/test_there.py"]


def test_fixture_chain_stays_inside_its_own_test_directory(repo):
    """Фикстуры conftest одного каталога тестов видны только его тестам: соседний каталог их не получает."""
    extra = {
        "tools/tests/conftest.py": CHAIN,
        "tools/tests/test_outer.py": "def test_x(outer):\n    assert outer == 2\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tools/tests/test_outer.py"]


def test_root_conftest_is_loaded_by_every_test(repo):
    """Корневой conftest.py pytest грузит раньше всех: его импорт — зависимость каждого теста."""
    extra = {"conftest.py": "import orchestration.deep.leaf\n\n\ndef pytest_addoption(parser):\n    return None\n"}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]


def test_plain_fixture_between_shared_statements_is_not_made_autouse(repo):
    """Общая часть conftest — её собственные инструкции, а не всё между первой и последней: обычная
    фикстура, стоящая между ними, действует только на тех, кто её просит."""
    extra = {
        "tests/conftest.py": (
            "import pytest\n\n\nX = 1\n\n\n@pytest.fixture()\ndef solo():\n    import orchestration.deep.leaf\n"
            "    return 1\n\n\n@pytest.fixture(autouse=True)\ndef gate(monkeypatch):\n    return 0\n\n\n"
            "@pytest.fixture()\ndef used(solo):\n    return solo\n"),
        "tests/test_uses.py": "def test_x(used):\n    assert used == 1\n",
        "tests/test_plain.py": "def test_z():\n    assert 1\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_uses.py"]


def test_autouse_fixture_of_a_fixture_touches_every_test_of_its_directory(repo):
    """autouse outer(inner): inner просит не тест, а фикстура — зависимость всё равно у всех тестов каталога."""
    extra = {"tests/conftest.py": CHAIN.replace(
        "@pytest.fixture()\ndef outer", "@pytest.fixture(autouse=True)\ndef outer")}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]


@pytest.mark.parametrize("mark", [
    "pytestmark = pytest.mark.usefixtures('inner')\n",
    "@pytest.mark.usefixtures('inner')\n@pytest.fixture(autouse=True)\ndef gate(monkeypatch):\n    return 0\n",
])
def test_fixture_named_by_conftest_mark_or_by_autouse_fixture_touches_every_test(repo, mark):
    """usefixtures в conftest и пометка самой autouse-фикстуры: фикстура запрошена без текста теста."""
    extra = {"tests/conftest.py": (
        "import pytest\n\n\n@pytest.fixture()\ndef inner():\n    import orchestration.deep.leaf\n    return 1\n\n\n"
        + mark)}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]


def test_fixture_requested_by_a_computed_name_selects_the_test_for_every_change(repo):
    """request.getfixturevalue(переменная): какая фикстура исполнится, карте не видно — тест выбирается всегда."""
    extra = {
        "tests/conftest.py": "import pytest\n\n\n@pytest.fixture()\ndef inner():\n    import orchestration.deep.leaf\n    return 1\n",
        "tests/test_gap.py": "def test_x(request, name):\n    return request.getfixturevalue(name)\n",
    }
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and "tests/test_gap.py" in sel.selected
    literal = build(repo, {**extra, "tests/test_gap.py": (
        "def test_x(request):\n    return request.getfixturevalue('inner')\n")}).select(["orchestration/deep/leaf.py"])
    assert "tests/test_gap.py" in literal.selected and len(literal.selected) == 2


def test_imports_outside_the_repository_are_not_full(repo):
    extra = {"tests/test_ext.py": (
        "import importlib, json, sys\n"
        "importlib.import_module('os.path')\n"
        "LITERAL = __import__('json')\n"
        "CMD = [sys.executable, '-m', 'json.tool']\n"
    )}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py"]


def test_literal_import_absent_from_the_repository_creates_no_dependency(repo):
    """Литеральный импорт мимо индекса ведёт вне репозитория и от его файлов не зависит;
    окружение (установленные пакеты) селектор не спрашивает."""
    extra = {"tests/test_third.py": "import slack_not_installed_anywhere\nimport no_such_module\n"}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and "tests/test_third.py" not in sel.selected


def test_python_dash_m_of_repo_module_is_an_import(repo):
    extra = {"tests/test_m.py": "import sys\n\nCMD = [sys.executable, '-m', 'tools.lib']\n"}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_m.py"]


def test_code_string_of_python_dash_c_is_followed(repo):
    extra = {"tests/test_c.py": "import sys\n\nCMD = [sys.executable, '-c', 'import tools.lib']\n"}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_c.py"]


def test_dash_m_of_git_commit_is_not_a_python_module(repo):
    """git commit -m x и setfacl -m … — не `python -m`: неразрешённым не становятся."""
    extra = {"tests/test_git.py": (
        "import subprocess\n\n"
        "CMD = ['git', 'commit', '-q', '--allow-empty', '-m', 'x']\n"
        "ACL = ['setfacl', '-m', 'u:nobody:rwx,m::---', 'd']\n"
    )}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and "tests/test_git.py" not in sel.selected


def test_bare_string_mentioning_import_is_not_code(repo):
    extra = {"tests/test_text.py": "NOTE = \"before import x after\"\n"}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and "tests/test_text.py" not in sel.selected


def test_code_and_module_arguments_may_be_string_constants(repo):
    """python -c/-m и exec берут код или модуль константой — этого или другого модуля."""
    extra = {
        "tools/lib.py": "CODE = 'import tools.lib'\n",
        "tests/test_k.py": (
            "import sys\nimport tools.lib\n\nCODE2 = 'import tools.lib'\n"
            "CMD = [sys.executable, '-c', 'import tools.lib']\n"
            "EXE = [sys.executable, '-c', tools.lib.CODE]\n"
            "MODULE = [sys.executable, '-m', CODE2]\n"
            "exec(tools.lib.CODE)\n"
        ),
    }
    graph = build(repo, extra)
    assert "tests/test_k.py" not in graph._uncertain_tests()
    assert graph.select(["tools/lib.py"]).selected == ["tests/test_b.py", "tests/test_k.py"]


UNCERTAIN = "в карте теста неразрешённое — {}: {}"


@pytest.mark.parametrize("source,why", [
    ("import importlib, sys\nimportlib.import_module(sys.argv[1])\n",
     "динамический импорт: import_module(<вычисляемое имя>)"),
    ("def x(:\n", "не разобран (SyntaxError)"),
    ("import orchestration.deep\nfrom . import missing_sibling\n", "импорт не разрешён: ."),
], ids=["динамический", "разбор", "относительный"])
def test_unresolved_in_a_test_map_selects_that_test_for_every_change(repo, source, why):
    """Неразрешённое в карте теста может быть чем угодно: тест выбирается всегда, набор — не полный."""
    graph = build(repo, {"tests/test_gap.py": source})
    sel = graph.select(["orchestration/mod.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_gap.py"]
    assert sel.reason["tests/test_gap.py"] == [UNCERTAIN.format("tests/test_gap.py", why)]
    data = graph.select(["data/x.json"])
    assert data.full is False and data.selected == ["tests/test_b.py", "tests/test_gap.py"]


def test_unresolved_in_a_helper_selects_tests_that_reach_the_helper(repo):
    extra = {
        "tests/helper_dyn.py": "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n",
        "tests/test_via_helper.py": "import helper_dyn\n\n\ndef test_ok():\n    assert helper_dyn.load('os')\n",
        "tests/test_other.py": "X = 1\n",
    }
    sel = build(repo, extra).select(["data/x.json"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_via_helper.py"]
    assert sel.reason["tests/test_via_helper.py"] == [UNCERTAIN.format(
        "tests/helper_dyn.py", "динамический импорт: import_module(<вычисляемое имя>)")]


def test_unresolved_outside_the_reach_of_tests_is_ignored(repo):
    sel = build(repo, {"tools/scratch.py": "def x(:\n"}).select(["orchestration/mod.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py"]


@pytest.mark.parametrize("how,why", [
    ("не-разобран", "не разобран (SyntaxError)"),
    ("не-читается", "не разобран (PermissionError)"),
])
def test_conftest_that_cannot_be_parsed_or_read_selects_every_test_under_it(repo, monkeypatch, how, why):
    """conftest.py цепочки не разбирается или не читается: что в нём — карте не видно, и с ним pytest не пройдёт
    ни одного теста каталога. Все они выбираются всегда с причиной «не разобран»; тест другого каталога — нет.
    Раньше карта падала KeyError на тексте такого conftest и на любое изменение отвечала «ошибка селектора»."""
    extra = {"tests/test_here.py": "def test_x():\n    assert 1\n", "tools/tests/test_there.py": "def test_y():\n    assert 1\n"}
    if how == "не-разобран":
        extra["tests/conftest.py"] = "def broken(:\n"
    else:
        real = Path.read_bytes

        def unreadable(self):
            if self == repo / "tests" / "conftest.py":
                raise PermissionError("Permission denied")
            return real(self)

        monkeypatch.setattr(Path, "read_bytes", unreadable)
    graph = build(repo, extra)
    sel = graph.select(["orchestration/mod.py"])
    assert sel.full is False
    assert sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_here.py", "tests/test_hooks.py"]
    assert sel.reason["tests/test_here.py"] == [UNCERTAIN.format("tests/conftest.py", why)]
    assert "tools/tests/test_there.py" not in graph._uncertain_tests()


# --- вычисляемые зависимости: путь, модуль или код, которого карте не видно --------------------------------

COMPUTED = [
    ("import os\nfrom pathlib import Path\n\n\ndef test_gap():\n    return Path(os.environ['CFG']).read_text()\n",
     "вычисляемый путь: Path(...)"),
    ("def test_gap(name):\n    return open(f'hooks/{name}.py').read()\n", "вычисляемый путь: open(...)"),
    ("import os\n\n\ndef test_gap():\n    path = os.environ['CFG']\n    return open(path).read()\n",
     "вычисляемый путь: open(...)"),
    ("import os\n\n\ndef test_gap():\n    return sorted(os.listdir(os.environ['DIR']))\n", "вычисляемый путь: listdir(...)"),
    ("import shutil\n\n\ndef test_gap():\n    return shutil.rmtree(os.environ['DIR'])\n", "вычисляемый путь: rmtree(...)"),
    ("import os\n\n\ndef test_gap(d):\n    return os.path.exists(f'{d}/x.json')\n", "вычисляемый путь: exists(...)"),
    ("import os\n\n\ndef test_gap(name):\n    return open(os.path.join(os.environ['BASE'], name)).read()\n",
     "вычисляемый путь: open(...)"),
    ("def test_gap():\n    return get_path().read_text()\n", "вычисляемый путь: read_text(...)"),
    ("import os\n\n\ndef test_gap():\n    base = os.environ['BASE']\n    return base.parent.read_text()\n",
     "вычисляемый путь: parent(...)"),
    ("import importlib.util, os\n\n\ndef test_gap():\n    return importlib.util.spec_from_file_location('m', os.environ['MOD'])\n",
     "динамический импорт: spec_from_file_location(<вычисляемый путь>)"),
    ("import os, runpy\n\n\ndef test_gap():\n    return runpy.run_path(os.environ['SCRIPT'])\n",
     "динамический импорт: run_path(<вычисляемый путь>)"),
    ("import sys\n\n\ndef test_gap(mod):\n    return [sys.executable, '-m', mod]\n", "динамический импорт: -m(<вычисляемое имя>)"),
    ("import sys\n\n\ndef test_gap(code):\n    return [sys.executable, '-c', code]\n", "исполняется вычисляемый код: -c(<вычисляемое>)"),
    ("def test_gap(code):\n    return eval(code)\n", "исполняется вычисляемый код: eval(...)"),
]
COMPUTED_IDS = ["Path", "open-f", "open", "listdir", "rmtree", "exists", "join-open", "read_text", "parent",
                "spec", "run_path", "-m", "-c", "eval"]


@pytest.mark.parametrize("source,why", COMPUTED, ids=COMPUTED_IDS)
def test_computed_path_module_or_code_in_a_test_selects_it_for_every_change(repo, source, why):
    """Путь, модуль или код вычисляются — карта не видит какие: тест выбирается всегда, а не молча пропускается."""
    graph = build(repo, {"tests/test_gap.py": source})
    sel = graph.select(["data/x.json"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_gap.py"]
    assert sel.reason["tests/test_gap.py"] == [UNCERTAIN.format("tests/test_gap.py", why)]



def test_computed_path_to_a_module_nobody_imports_is_not_a_silent_skip(repo):
    """Модуль без читателей раньше не выбирал никого: вычисляемый путь к нему — не пустой выбор."""
    extra = {
        "tools/orphan.py": "X = 1\n",
        "tests/test_gap.py": "import os, runpy\n\n\ndef test_gap():\n    return runpy.run_path(os.environ['SCRIPT'])\n",
    }
    sel = build(repo, extra).select(["tools/orphan.py"])
    assert sel.full is False and sel.selected == ["tests/test_gap.py"]


def test_helper_of_the_test_file_fed_with_an_unseen_path_selects_that_file(repo):
    """Параметр помощника — аргументы его вызовов в этом файле; путь из окружения дошёл до open — файл неразрешён."""
    extra = {
        "tests/test_via_helper.py": (
            "import os\n\n\ndef load(p):\n    return open(p).read()\n\n\n"
            "def test_ok():\n    return load(os.environ['CFG'])\n"),
        "tests/test_other.py": "X = 1\n",
    }
    sel = build(repo, extra).select(["data/x.json"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_via_helper.py"]
    assert sel.reason["tests/test_via_helper.py"] == [
        UNCERTAIN.format("tests/test_via_helper.py", "вычисляемый путь: open(...)")]


def test_paths_known_to_be_outside_or_resolved_are_not_unresolved(repo):
    """tmp_path — вне репозитория; вычисляемый хвост при известном основании читается; текстовая склейка — не путь."""
    source = (
        "import os, shutil\nfrom pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_ok(tmp_path):\n"
        "    Path(tmp_path).mkdir(exist_ok=True)\n"
        "    shutil.rmtree(tmp_path / 'x')\n"
        "    names = ','.join(sorted(os.listdir(tmp_path)))\n"
        "    return (ROOT / os.environ['REL']).read_text() + open(str(tmp_path / 'y')).read() + names\n"
    )
    graph = build(repo, {"tests/test_ok.py": source})
    assert "tests/test_ok.py" not in graph._uncertain_tests()


def test_literal_tail_joined_to_an_unknown_base_still_reads_its_directory(repo):
    extra = {"tests/test_tail.py": (
        "import os\n\n\ndef test_tail(base):\n"
        "    return sorted(os.listdir(os.path.join(base, 'hooks')))\n")}
    sel = build(repo, extra).select(["hooks/hook_one.py"])
    assert sel.full is False and sel.selected == ["tests/test_hooks.py", "tests/test_tail.py"]
    assert "tests/test_tail.py" not in build(repo, extra)._uncertain_tests()


def test_os_path_join_keeps_the_repository_base(repo):
    """os.path.join(ROOT, 'hooks') — тот же каталог, что ROOT / 'hooks': glob по нему читает его."""
    extra = {"tests/test_join.py": (
        "import os\nfrom pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_join():\n    return sorted(Path(os.path.join(ROOT, 'hooks')).glob('*.py'))\n")}
    sel = build(repo, extra).select(["hooks/hook_one.py"])
    assert sel.full is False and sel.selected == ["tests/test_hooks.py", "tests/test_join.py"]


ORPHAN_PREFIX = [
    ("склейка", "import os\n\n\ndef test_gap():\n"
     "    return open('fixtures/case_' + os.environ['N'] + '.json').read()\n"),
    ("join", "import os\n\n\ndef test_gap(n):\n"
     "    return open(os.path.join('fixtures', 'case_' + n + '.json')).read()\n"),
    ("Path", "import os\nfrom pathlib import Path\n\n\ndef test_gap():\n"
     "    return Path('fixtures/case_' + os.environ['N'] + '.json').read_text()\n"),
]


@pytest.mark.parametrize("name,source", ORPHAN_PREFIX, ids=[name for name, _ in ORPHAN_PREFIX])
def test_literal_prefix_that_names_no_file_or_directory_is_unresolved(repo, name, source):
    """fixtures/case_ + переменная: префикс — не каталог и не файл, читать по нему нечего. Раньше такой
    путь не выбирал тест ни для одного файла и неразрешённым не считался — теперь тест выбирается всегда."""
    extra = {"fixtures/case_1.json": "{}\n", "tools/orphan.py": "X = 1\n", "tests/test_gap.py": source}
    graph = build(repo, extra)
    assert graph.select(["tools/orphan.py"]).selected == ["tests/test_gap.py"]
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_gap.py"]
    assert "вычисляемый путь" in graph._uncertain_tests()["tests/test_gap.py"]


@pytest.mark.parametrize("name,tail", [
    ("целый-каталог", "os.environ['N']"),
    ("целый-файл", "'case_1.json'"),
])
def test_literal_prefix_that_names_a_whole_directory_or_file_is_read(repo, name, tail):
    """fixtures + переменная: префикс называет карте весь каталог — тест читает его целиком; литерал до
    конца — читает файл. Неразрешённым такой путь не становится."""
    extra = {
        "fixtures/case_1.json": "{}\n",
        "tests/test_dir.py": (
            "import os\n\n\ndef test_dir(n):\n"
            f"    return open(os.path.join(n, 'fixtures', {tail})).read()\n"),
    }
    graph = build(repo, extra)
    assert "tests/test_dir.py" not in graph._uncertain_tests()
    sel = graph.select(["fixtures/case_1.json"])
    assert sel.full is False and sel.selected == ["tests/test_dir.py"]


@pytest.mark.parametrize("source", [
    "import os\nfrom pathlib import Path\n\n\ndef test_gap():\n    return (Path.cwd() / os.environ['SUB']).read_text()\n",
    "from pathlib import Path\n\n\ndef test_gap(repo):\n    return (Path.cwd() / repo).read_text()\n",
    "from pathlib import Path\n\n\ndef test_gap(name):\n    return (Path.cwd() / 'no-such' / name).read_text()\n",
], ids=["cwd-окружение", "cwd-параметр", "cwd-литерал-без-пути"])
def test_computed_prefix_with_a_known_base_and_no_exact_path_is_unresolved(repo, source):
    """Path.cwd() / переменная: основание известно (каталог запуска — корень репозитория), а точного пути нет —
    вычисляемая часть не называет карте ни файла, ни каталога. Раньше кандидат считался размещённым одним
    основанием и в неразрешённое не попадал: тест мог выбираться пустым."""
    extra = {"tools/orphan.py": "X = 1\n", "tests/test_gap.py": source}
    graph = build(repo, extra)
    assert graph.select(["tools/orphan.py"]).selected == ["tests/test_gap.py"]
    assert "вычисляемый путь" in graph._uncertain_tests()["tests/test_gap.py"]


def test_literal_tail_after_a_computed_prefix_names_the_file_and_is_not_unresolved(repo):
    """Контроль к предыдущему: вычисляемый префикс, за которым стоит литерал, называющий карте файл, — точный
    путь есть (тот же поиск по хвосту, что при чтении); неразрешённым он не становится."""
    extra = {"tests/test_gap.py": (
        "from pathlib import Path\n\n\ndef test_gap(repo):\n    return (Path.cwd() / repo / 'x.json').read_text()\n")}
    graph = build(repo, extra)
    assert "tests/test_gap.py" not in graph._uncertain_tests()
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_gap.py"]


# --- источник, которого карте не видно, доходит до операнда-пути ------------------------------------------------

UNSEEN = [
    ("helper-return-env", {"tests/test_gap.py": (
        "import os\n\n\ndef cfg():\n    return os.environ['CFG']\n\n\ndef test_gap():\n    return open(cfg()).read()\n")}),
    ("helper-return-argv", {"tests/test_gap.py": (
        "import sys\n\n\ndef cfg():\n    return sys.argv[1]\n\n\ndef test_gap():\n    return open(cfg()).read()\n")}),
    ("helper-module-return-env", {
        "tests/helper_env.py": "import os\n\n\ndef cfg():\n    return os.environ['CFG']\n",
        "tests/test_gap.py": "from helper_env import cfg\n\n\ndef test_gap():\n    return open(cfg()).read()\n"}),
    ("fixture-return-env", {"tests/test_gap.py": (
        "import os\n\nimport pytest\n\n\n@pytest.fixture\ndef p():\n    return os.environ['CFG']\n\n\n"
        "def test_gap(p):\n    return open(p).read()\n")}),
    ("conftest-fixture-return-env", {
        "tests/conftest.py": "import os\n\nimport pytest\n\n\n@pytest.fixture\ndef p():\n    return os.environ['CFG']\n",
        "tests/test_gap.py": "def test_gap(p):\n    return open(p).read()\n"}),
    ("fixture-object-method", {"tests/test_gap.py": (
        "import os\n\nimport pytest\n\n\nclass Helper:\n    def path(self):\n        return os.environ['CFG']\n\n\n"
        "@pytest.fixture\ndef helper():\n    return Helper()\n\n\n"
        "def test_gap(helper):\n    return helper.path().read_text()\n")}),
    ("closure", {"tests/test_gap.py": (
        "import os\n\n\ndef test_gap():\n    def inner():\n        return os.environ['CFG']\n    return open(inner()).read()\n")}),
    ("class-attribute", {"tests/test_gap.py": (
        "import os\n\n\nclass C:\n    CFG = os.environ['CFG']\n\n\ndef test_gap():\n    return open(C.CFG).read()\n")}),
    ("global", {"tests/test_gap.py": (
        "import os\n\n\nCFG = 'a.json'\n\n\ndef set_it():\n    global CFG\n    CFG = os.environ['CFG']\n\n\n"
        "def test_gap():\n    set_it()\n    return open(CFG).read()\n")}),
    ("nonlocal", {"tests/test_gap.py": (
        "import os\n\n\ndef test_gap():\n    p = 'a.json'\n\n    def set_it():\n        nonlocal p\n"
        "        p = os.environ['CFG']\n    set_it()\n    return open(p).read()\n")}),
    ("default-argument", {"tests/test_gap.py": (
        "import os\n\n\ndef load(p=os.environ['CFG']):\n    return open(p).read()\n\n\ndef test_gap():\n    return load()\n")}),
    ("staticmethod", {"tests/test_gap.py": (
        "import os\n\n\nclass C:\n    @staticmethod\n    def cfg():\n        return os.environ['CFG']\n\n\n"
        "def test_gap():\n    return open(C.cfg()).read()\n")}),
    ("shell-script-computed", {"tests/test_gap.py": (
        "import os, subprocess\n\n\ndef test_gap():\n    return subprocess.run(['sh', os.environ['SCRIPT']])\n")}),
    ("open-keyword", {"tests/test_gap.py": (
        "import os\n\n\ndef test_gap():\n    return open(file=os.environ['CFG']).read()\n")}),
    ("path-keyword", {"tests/test_gap.py": (
        "import os\nfrom pathlib import Path\n\n\ndef test_gap():\n    return Path(file=os.environ['CFG']).read_text()\n")}),
    ("file-content-as-path", {"tests/test_gap.py": (
        "import os\n\n\ndef test_gap():\n    return open(open(os.environ['LIST']).read()).read()\n")}),
    ("generator-helper", {"tests/test_gap.py": (
        "import os\n\n\ndef configs():\n    yield os.environ['CFG']\n\n\n"
        "def test_gap():\n    return [open(c).read() for c in configs()]\n")}),
    ("env-set-by-a-fixture-not-every-test-requests", {"tests/test_gap.py": (
        "import os\n\nimport pytest\n\n\n@pytest.fixture\ndef iso(monkeypatch, tmp_path):\n"
        "    monkeypatch.setenv('K', str(tmp_path))\n\n\ndef test_gap():\n    return open(os.environ['K']).read()\n")}),
    ("env-set-in-a-helper", {"tests/test_gap.py": (
        "import os\n\n\ndef prepare():\n    os.environ['K'] = 'data/x.json'\n\n\n"
        "def test_gap():\n    return open(os.environ['K']).read()\n")}),
    ("path-in-a-keyword-of-tempfile", {"tests/test_gap.py": (
        "import os, tempfile\n\n\ndef test_gap():\n    return tempfile.NamedTemporaryFile(dir=os.environ['D'])\n")}),
    ("varargs-fed-with-env", {"tests/test_gap.py": (
        "import os\n\n\ndef populate(bin_dir, *names):\n    return [(bin_dir / n).mkdir() for n in names]\n\n\n"
        "def test_gap(tmp_path):\n    return populate(tmp_path, os.environ['N'])\n")}),
    ("path-in-a-keyword-of-glob", {"tests/test_gap.py": (
        "import glob, os\n\n\ndef test_gap():\n    return glob.glob('*.json', root_dir=os.environ['D'])\n")}),
]


@pytest.mark.parametrize("files", [files for _, files in UNSEEN], ids=[name for name, _ in UNSEEN])
def test_unseen_source_behind_a_path_operand_is_never_a_silent_skip(repo, files):
    """Источник, которого карта не видит (окружение, argv, чужой вызов, атрибут), доходит до операнда-пути
    через что угодно — return помощника или фикстуры, замыкание, атрибут класса, global/nonlocal,
    умолчание, kwargs, генератор: тест выбирается всегда, а не пропускается молча."""
    graph = build(repo, files)
    assert "tests/test_gap.py" in graph._uncertain_tests()
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_gap.py"]


SEEN = [
    ("helper-call-argument", {"tests/test_ok.py": (
        "import os\n\n\ndef load(p):\n    return open(p).read()\n\n\n"
        "def test_ok(tmp_path):\n    return load(tmp_path / 'a.json')\n")}),
    ("fixture-tuple-unpacked", {"tests/test_ok.py": (
        "import pytest\n\n\n@pytest.fixture\ndef rig(tmp_path):\n    source = tmp_path / 'source'\n"
        "    home = tmp_path / 'home'\n    return source, home, tmp_path / 'receipt.json'\n\n\n"
        "def test_ok(rig):\n    source, home, receipt = rig\n"
        "    home.mkdir()\n    return (source / 'a').read_text() + str(receipt)\n")}),
    ("helper-return-tmp", {"tests/test_ok.py": (
        "def install(tmp):\n    return tmp / 'receipt.json'\n\n\n"
        "def test_ok(tmp_path):\n    receipt = install(tmp_path)\n    return receipt.read_text()\n")}),
    ("tmp-fixture-method", {"tests/test_ok.py": (
        "import os\n\n\ndef test_ok(tmp_path_factory):\n    d = tmp_path_factory.mkdtemp()\n"
        "    return sorted(os.listdir(d))\n")}),
    ("parent-of-a-local-name", {"tests/test_ok.py": (
        "def test_ok(tmp_path):\n    own = tmp_path / '.claude' / 'skills' / 'own'\n"
        "    own.parent.mkdir(parents=True, exist_ok=True)\n    return own.name\n")}),
    ("tempfile", {"tests/test_ok.py": (
        "import tempfile\nfrom pathlib import Path\n\n\ndef test_ok():\n"
        "    with tempfile.TemporaryDirectory() as d:\n        return (Path(d) / 'x.json').read_text()\n")}),
    ("home", {"tests/test_ok.py": (
        "from pathlib import Path\n\n\ndef test_ok():\n    return (Path.home() / '.ssh').mkdir()\n")}),
    ("relative-to-and-as-posix", {"tests/test_ok.py": (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def carrier(tmp_path, test):\n    return (test / 'a').relative_to(ROOT).as_posix()\n\n\n"
        "def test_ok(tmp_path):\n    return sorted(carrier(tmp_path, tmp_path / 'sub') for _ in range(2))\n")}),
    ("shell-bundled-option", {"tests/test_ok.py": (
        "import subprocess\n\n\ndef test_ok(tmp_path):\n"
        "    return subprocess.run(['bash', '-lc', f'echo {tmp_path}'], capture_output=True)\n")}),
    ("class-literal-attribute", {"tests/test_ok.py": (
        "class Files:\n    NAME = 'x.json'\n\n\ndef test_ok():\n    return open(Files.NAME).read()\n")}),
    ("module-path-constant", {
        "tests/helper_const.py": (
            "from pathlib import Path\n\nHOOK = Path(__file__).resolve().parents[1] / 'hooks' / 'deny.sh'\n"),
        "tests/test_ok.py": (
            "import subprocess\n\nimport helper_const\n\n\n"
            "def test_ok():\n    return subprocess.run(['bash', str(helper_const.HOOK)])\n")}),
    ("readlink-of-a-test-made-link", {"tests/test_ok.py": (
        "import os\n\n\ndef test_ok(tmp_path):\n    link = tmp_path / 'l'\n"
        "    link.symlink_to(tmp_path / 't')\n    return os.path.realpath(os.readlink(link))\n")}),
    ("module-alias-constant", {
        "tests/helper_pc.py": "TIMER = 'systemd/timer.unit'\n",
        "tests/test_ok.py": (
            "from helper_pc import TIMER as T\n\n\ndef test_ok(tmp_path):\n"
            "    return (tmp_path / T).read_text()\n")}),
    ("module-alias-attribute", {
        "tests/helper_pc.py": "TIMER = 'systemd/timer.unit'\n",
        "tests/test_ok.py": (
            "import helper_pc as PC\n\n\ndef test_ok(tmp_path):\n    return (tmp_path / PC.TIMER).read_text()\n")}),
    ("helper-with-varargs", {"tests/test_ok.py": (
        "def populate(bin_dir, *names):\n    bin_dir.mkdir()\n"
        "    for name in names:\n        (bin_dir / name).write_text('x')\n    return bin_dir\n\n\n"
        "def test_ok(tmp_path):\n    return populate(tmp_path / 'bin', 'codex', 'glm')\n")}),
    ("env-set-for-every-test", {"tests/test_ok.py": (
        "import os\n\nimport pytest\n\n\n@pytest.fixture(autouse=True)\n"
        "def _iso(monkeypatch, tmp_path):\n    monkeypatch.setenv('HW_STATE_HOME', str(tmp_path / 'hw-state'))\n\n\n"
        "def test_ok():\n    return open(os.environ['HW_STATE_HOME'] + '/x.json').read()\n")}),
    ("env-set-at-module-level", {"tests/test_ok.py": (
        "import os\nfrom pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n"
        "os.environ['AGENTS_HOME'] = str(ROOT)\n\n\ndef test_ok():\n    return open(os.environ['AGENTS_HOME']).read()\n")}),
]


@pytest.mark.parametrize("files", [files for _, files in SEEN], ids=[name for name, _ in SEEN])
def test_value_known_to_come_from_outside_or_from_a_literal_is_not_unresolved(repo, files):
    """Путь растёт из tmp_path, tempfile, дома, литерала или переменной, заданной всем тестам файла:
    он не вычисляемый вслепую — тест не выбирается всегда."""
    graph = build(repo, files)
    assert "tests/test_ok.py" not in graph._uncertain_tests(), graph._uncertain_tests()


def test_plain_update_call_is_not_environ_and_does_not_break_the_map(repo):
    """Простой вызов update(row, **values) — не os.environ.update: разбор не падает, окружение не
    связывается, отбор идёт дальше по обычным правилам (issue #1176: 'Name' object has no attribute
    'value' обрывал всю карту)."""
    extra = {"tests/test_update.py": (
        "def update(row, **values):\n"
        "    row.update(values)\n"
        "    return row\n\n\n"
        "def test_update():\n"
        "    return update({'k': 1}, k=2)\n")}
    graph = build(repo, extra)
    assert "tests/test_update.py" not in graph._uncertain_tests(), graph._uncertain_tests()
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py"]


def test_environ_update_with_literal_dict_still_binds_keys(repo):
    """os.environ.update({'K': 'data/x.json'}) — работает как раньше: ключ связан, литерал читается."""
    extra = {"tests/test_ok.py": (
        "import os\n\n" "os.environ.update({'K': 'data/x.json'})\n\n\n"
        "def test_ok():\n"
        "    return open(os.environ['K']).read()\n")}
    graph = build(repo, extra)
    assert "tests/test_ok.py" not in graph._uncertain_tests(), graph._uncertain_tests()
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_ok.py"]


def test_bare_joinpath_call_does_not_break_the_map(repo):
    """Простой вызов joinpath(...) без получателя — не метод пути: разбор не падает, аргументы
    собираются как у join, отбор продолжается."""
    extra = {"tests/test_join.py": (
        "def joinpath(*parts):\n"
        "    return '/'.join(parts)\n\n\n"
        "def test_join():\n"
        "    return open(joinpath('data', 'x.json')).read()\n")}
    graph = build(repo, extra)
    assert "tests/test_join.py" not in graph._uncertain_tests(), graph._uncertain_tests()
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_join.py"]


def test_path_constant_of_a_repo_module_is_followed_into_the_test(repo):
    """mod.HOOK — константа-путь другого модуля: тест, подавший её интерпретатору, читает этот файл."""
    files = dict(SEEN[[name for name, _ in SEEN].index("module-path-constant")][1])
    graph = build(repo, {**files, "hooks/deny.sh": "#!/bin/sh\n"})
    sel = graph.select(["hooks/deny.sh"])
    assert sel.full is False and sel.selected == ["tests/test_hooks.py", "tests/test_ok.py"]
    assert sel.reason["tests/test_ok.py"] == ["tests/test_ok.py → hooks/deny.sh"]


def test_string_constant_of_a_repo_module_under_an_import_alias_is_followed(repo):
    """from mod import CONST as C: литернал модуля — путь и под псевдонимом импорта."""
    files = dict(SEEN[[name for name, _ in SEEN].index("module-alias-constant")][1])
    sel = build(repo, {**files, "systemd/timer.unit": "[Unit]\n"}).select(["systemd/timer.unit"])
    assert sel.full is False and sel.selected == ["tests/test_ok.py"]


def test_shell_script_by_literal_selects_test_that_runs_it(repo):
    extra = {
        "root-scripts/deploy.sh": "#!/bin/sh\nexit 0\n",
        "tests/test_deploy.py": (
            "import subprocess, sys\nfrom pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
            "def test_deploy():\n"
            "    return subprocess.run(['sh', str(ROOT / 'root-scripts' / 'deploy.sh')]).returncode\n"
        ),
    }
    sel = build(repo, extra).select(["root-scripts/deploy.sh"])
    assert sel.full is False and sel.selected == ["tests/test_deploy.py"]


def test_path_expressions_are_understood_in_their_usual_forms(repo):
    """Одна и та же запись пути разными способами — все ведут к читателю файла."""
    forms = (
        "import os\nfrom pathlib import Path\nimport orchestration.deep.leaf\n\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "A = (ROOT / 'data').parent / 'data' / 'x.json'\n"
        "B = Path(orchestration.deep.leaf.__file__).resolve().parents[2] / 'data' / 'x.json'\n"
        "C = os.path.join(ROOT, 'data', 'x.json')\n"
        "D = Path(ROOT / 'data').joinpath('x.json')\n"
        "E = str(ROOT / 'data') + '/x.json'\n"
        "F = os.path.dirname(str(ROOT / 'data' / 'x.json' / 'y'))\n"
        "G = Path.cwd() / 'data' / 'x.json'\n"
        "H = ROOT.parents[9] / 'x.json'\n"
        "I = (ROOT / 'data' / '%s') % 'x.json'\n"
        "J = os.path.join(ROOT, 'data', which)\n"
    )
    graph = build(repo, {"tests/test_forms.py": forms})
    assert graph.select(["data/x.json"]).selected == ["tests/test_b.py", "tests/test_forms.py"]


def test_repo_root_with_a_computed_tail_reads_the_whole_repository(repo):
    extra = {
        "docs/any.md": "# any\n",
        "tests/test_wide.py": (
            "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
            "def read(rel):\n    return (ROOT / rel).read_text()\n"
        ),
    }
    sel = build(repo, extra).select(["docs/any.md"])
    assert sel.full is False and sel.selected == ["tests/test_wide.py"]
    assert sel.reason["tests/test_wide.py"] == ["tests/test_wide.py → docs/any.md"]


def test_text_operations_on_a_directory_name_are_not_reads(repo):
    """f.startswith("tools/") — сравнение строк: каталог не читается (файл-литерал — всё равно читатель)."""
    extra = {"tests/test_text_dir.py": (
        "PREFIX = 'tools/'\nFILE = 'tools/lib.py'\nassert FILE.startswith(PREFIX)\n")}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_text_dir.py"]
    hook = build(repo, {"tests/test_text_dir.py": "assert 'x'.startswith('hooks/')\n"}).select(["hooks/hook_one.py"])
    assert hook.full is False and hook.selected == ["tests/test_hooks.py"]


def test_namespace_directory_import_depends_on_the_whole_directory(repo):
    sel = build(repo, {"tests/test_ns.py": "import tools\n"}).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_ns.py"]


def test_relative_import_above_the_repository_root_is_unresolved(repo):
    """Тест не в пакете: относительный импорт выше корня не разрешить ни статически, ни в рантайме."""
    graph = build(repo, {"tests/test_up.py": "from .. import nothing\nfrom ...deep import gone\n"})
    sel = graph.select(["data/x.json"])
    assert sel.selected == ["tests/test_b.py", "tests/test_up.py"]
    assert sel.reason["tests/test_up.py"] == [
        UNCERTAIN.format("tests/test_up.py", "импорт не разрешён: ..; импорт не разрешён: ...deep")]


def test_dynamic_import_from_an_attribute_of_an_unknown_object_is_unresolved(repo):
    extra = {
        "tests/helper_reg.py": (
            "import importlib\n\n\n"
            "def load(registry, key):\n"
            "    return importlib.import_module(registry[key].MODULE) or importlib.import_module(cfg.NAME)\n"),
        "tests/test_reg.py": "import helper_reg\n",
    }
    sel = build(repo, extra).select(["data/x.json"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_reg.py"]


def test_python_dash_m_list_without_the_interpreter_is_still_a_module_import(repo):
    """Хвост команды python без интерпретатора в списке (его дописывает обёртка): [-m, модуль]."""
    extra = {"tests/test_reexec.py": "REEXEC = ['-m', 'tools.lib']\n"}
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_reexec.py"]


def test_exec_of_computed_code_is_unresolved_but_a_method_named_exec_is_not(repo):
    extra = {
        "tests/test_exec.py": "CODE = 'import os'\nexec('import ' + 'os')\n",
        "tests/test_db.py": "class Cursor:\n    def exec(self, sql):\n        return sql\n\nCUR = Cursor().exec(query)\n",
    }
    graph = build(repo, extra)
    uncertain = graph._uncertain_tests()
    assert sorted(uncertain) == ["tests/test_exec.py"]
    assert uncertain["tests/test_exec.py"] == UNCERTAIN.format(
        "tests/test_exec.py", "исполняется вычисляемый код: exec(...)")


def test_exec_of_compiled_constant_follows_the_code(repo):
    extra = {
        "tools/lib.py": "CODE = 'import tools.lib'\n",
        "tests/test_compiled.py": "import tools.lib\nexec(compile(tools.lib.CODE, 'x', 'exec'), {})\n",
    }
    sel = build(repo, extra).select(["tools/lib.py"])
    assert sel.full is False and sel.selected == ["tests/test_b.py", "tests/test_compiled.py"]


def test_code_nested_deeper_than_the_map_reads_is_unresolved(repo):
    code = "import tools.lib"
    for _ in range(4):  # exec в exec в exec в exec: четвёртый уровень карта уже не читает
        code = f"exec({code!r})"
    graph = build(repo, {"tests/test_deep.py": f"CODE = {code!r}\nexec(CODE)\n"})
    sel = graph.select(["tools/lib.py"])
    assert sel.full is False and "tests/test_deep.py" in sel.selected
    assert graph._uncertain_tests()["tests/test_deep.py"] == UNCERTAIN.format(
        "tests/test_deep.py", "код вложен глубже трёх строк: карту не построить")


def test_unparsable_code_string_and_missing_files_are_ignored(repo):
    extra = {"tests/test_bad_code.py": "import sys\nCMD = [sys.executable, '-c', 'not python at all ((( ']\n"}
    _write(repo, extra)
    graph = test_select.Graph.build(repo, [*TREE, *extra, "bin/tool"])  # bin/tool нет на диске и он не .py
    sel = graph.select(["tools/lib.py"])
    assert sel.full is False and "tests/test_bad_code.py" not in sel.selected and sel.total == 4


def test_autouse_with_an_unknown_value_counts_as_on(repo):
    extra = {"tests/conftest.py": (
        "import pytest\n\nFLAG = len('ab') == 2\n\n\n@pytest.fixture(autouse=FLAG)\ndef gate():\n"
        "    import orchestration.deep.leaf\n")}
    sel = build(repo, extra).select(["orchestration/deep/leaf.py"])
    assert sel.full is False and sel.selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]


def test_selection_is_deterministic_and_sorted(repo):
    graph = build(repo)
    first = graph.select(["data/x.json", "tests/test_a.py", "hooks/hook_one.py"])
    second = graph.select(["hooks/hook_one.py", "tests/test_a.py", "data/x.json", "tests/test_a.py"])
    assert first == second
    assert first.selected == sorted(first.selected) == ["tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"]
    assert first.why_full == [] and sel_keys(first) == ["selected", "reason", "full", "why_full", "total"]


def sel_keys(selection):
    return list(test_select.to_json(selection))


# --- git: --path, --base, CLI ---------------------------------------------------------------------------------


def _commit(repo, files):
    _write(repo, files)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=repo, check=True, capture_output=True)


@pytest.fixture()
def git_repo(repo):
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("checkout", "-q", "-b", "feature")
    _commit(repo, {"orchestration/deep/leaf.py": "import os\n\nVALUE = 2\n"})
    return repo


def test_base_uses_diff_from_merge_base(git_repo):
    sha, changed = test_select.changed_since(git_repo, "main")
    assert sha == subprocess.run(["git", "rev-parse", "main"], cwd=git_repo, capture_output=True, text=True,
                                 check=True).stdout.strip()
    assert changed == [("M", "orchestration/deep/leaf.py")]


def run_cli(repo, capsys, *argv):
    """CLI в процессе: (код возврата, JSON из stdout)."""
    code = test_select.main(["--root", str(repo), *argv])
    return code, json.loads(capsys.readouterr().out)


def test_cli_paths_select_the_readers_and_print_the_documented_json(git_repo, capsys):
    code, data = run_cli(git_repo, capsys, "--path", "data/x.json", "tests/test_a.py")
    assert code == 0
    assert list(data) == ["selected", "reason", "full", "why_full", "total"]
    assert data["full"] is False and data["selected"] == ["tests/test_a.py", "tests/test_b.py"]
    assert data["reason"]["tests/test_a.py"] == ["изменён сам"] and data["total"] == 3


def test_cli_path_takes_directories_and_absolute_paths(git_repo, capsys):
    code, data = run_cli(git_repo, capsys, "--path", "hooks", str(git_repo / "tests" / "test_a.py"))
    assert code == 0 and data["selected"] == ["tests/test_a.py", "tests/test_hooks.py"]


def test_cli_directory_includes_new_files_not_yet_in_the_index(git_repo, capsys):
    """Новый файл в каталоге — тоже изменение: без читателя он даёт полный набор, а не тишину."""
    (git_repo / "data" / "new.json").write_text("{}\n", encoding="utf-8")
    (git_repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (git_repo / "data" / "__pycache__").mkdir()
    (git_repo / "data" / "__pycache__" / "junk.pth").write_text("", encoding="utf-8")  # git игнорирует
    code, data = run_cli(git_repo, capsys, "--path", "data")
    assert code == 0 and data["full"] is True
    assert data["why_full"] == ["data/new.json: файл вне карты — его не читает ни один тест"]


def test_cli_new_file_read_by_literal_path_selects_its_reader(git_repo, capsys):
    extra = {"tests/test_new.py": (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_new():\n    return (ROOT / 'data' / 'fresh.json').read_text()\n")}
    _write(git_repo, {**extra, "data/fresh.json": "{}\n"})
    code, data = run_cli(git_repo, capsys, "--path", "data/fresh.json", "tests/test_new.py")
    assert code == 0 and data["full"] is False and data["total"] == 4
    assert data["selected"] == ["tests/test_new.py"]


def test_cli_base_uses_diff_from_merge_base(git_repo, capsys):
    code, data = run_cli(git_repo, capsys, "--base", "main")
    assert code == 0 and data["selected"] == ["tests/test_a.py"]
    assert data["reason"]["tests/test_a.py"] == [
        "tests/test_a.py → tests/helper_a.py → orchestration/mod.py → orchestration/deep/leaf.py"]


def test_cli_script_entry_point(git_repo):
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "test_select.py"), "--base", "main"],
                          cwd=git_repo, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["selected"] == ["tests/test_a.py"]


@pytest.mark.parametrize("argv", [["--base", "no-such-ref"], ["--base", "origin/main"]])
def test_cli_failure_is_full_json_and_rc_1(repo, argv, capsys):
    """Неверная ссылка или не git-репозиторий — полный набор, а не пустой ответ."""
    code, data = run_cli(repo, capsys, *argv)  # repo — не git-репозиторий
    assert code == 1 and data["full"] is True and data["selected"] == []
    assert data["why_full"][0].startswith("ошибка селектора: git ")


def test_cli_without_git_on_path_is_full_json_and_rc_1(repo, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "")
    code, data = run_cli(repo, capsys, "--path", "data/x.json")
    assert code == 1 and data["full"] is True and data["why_full"][0].startswith("ошибка селектора: git ls-files -z")


@pytest.mark.parametrize("argv", [[], ["--root", "."], ["--path", "a.py", "--base", "main"]])
def test_cli_requires_exactly_one_source(argv):
    """Ни одного источника или два сразу — ошибка использования (rc 2), не «0 тестов»."""
    with pytest.raises(SystemExit) as exc:
        test_select.main(argv)
    assert exc.value.code == 2


# --- наблюдение полного прогона -------------------------------------------------------------------------------


RUN = ("77", "1")  # прогон отчёта: (GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT) — то же ожидает наблюдение
STAMP = dict(zip(("run_id", "run_attempt"), RUN))  # отметка прогона в отчёте — те же значения строками


def _report(path, *nodeids, errors=(), exitstatus=None, run=RUN, unfinished=False):
    """Отчёт плагина по итогам сессии: отметка прогона, отметка начала, nodeid упавших, файлы с ошибками сбора
    и код возврата pytest (по умолчанию 1, раз что-то упало, иначе 0). run=None — отчёт без отметки прогона
    (плагин вне Actions); unfinished — сессия оборвана: в отчёте только отметка начала."""
    stamp = dict(zip(("run_id", "run_attempt"), run)) if run else {}
    data = {**stamp, "started": True}
    if not unfinished:
        data |= {"failed": list(nodeids), "collect_errors": list(errors),
                 "exitstatus": int(bool(nodeids)) if exitstatus is None else exitstatus}
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_failed_files_come_from_the_plugin_report():
    """nodeid → файл теста; файл не опознан — остаётся nodeid."""
    tests = {"tests/test_a.py", "tests/test_b.py", "tests/test_hooks.py"}
    assert test_select.failed_files(
        ["tests/test_a.py::test_value", "tests/test_b.py::TestGroup::test_data", "tests/test_b.py::test_data[::x]",
         "tests/unknown_file.py::test_lost"], tests) == ["tests/test_a.py", "tests/test_b.py", "tests/unknown_file.py::test_lost"]
    assert test_select.failed_files([], tests) == []


def test_report_counts_only_with_the_session_start_mark(tmp_path):
    """Файла нет, он пуст, битый или без отметки начала сессии — отчёта нет. Одна отметка — сессия не дошла
    до итога. Полный отчёт — словарь с failed, collect_errors и exitstatus."""
    absent = tmp_path / "absent.json"
    assert test_select.read_report(None) is None and test_select.read_report(str(absent)) is None
    for text in ("", "{", "[]", '{"failed": []}', '{"started": "yes"}'):
        bad = tmp_path / "bad.json"
        bad.write_text(text, encoding="utf-8")
        assert test_select.read_report(str(bad)) is None, text
    report = tmp_path / "failed.json"
    report.write_text('{"started": true}', encoding="utf-8")
    assert test_select.read_report(str(report)) == {"started": True}
    _report(report, "tests/test_a.py::test_value")
    assert test_select.read_report(str(report)) == {**STAMP, "started": True, "failed": ["tests/test_a.py::test_value"],
                                                    "collect_errors": [], "exitstatus": 1}


def test_observe_line_names_selection_and_failures_outside_it(git_repo, tmp_path):
    report = _report(tmp_path / "failed.json", "tests/test_a.py::test_value", "tests/test_b.py::test_data",
                     "tests/unknown_file.py::test_lost")
    lines = test_select.observe(git_repo, report, base="main", run=RUN)
    assert lines[0] == ("селектор выбрал бы 1 из 3 файлов; упавшие вне выбора: "
                        "['tests/test_b.py', 'tests/unknown_file.py::test_lost']")
    assert lines[1] == "изменено файлов от merge-base с main: 1"


def test_observe_reports_the_full_run_reason(git_repo, tmp_path):
    _commit(git_repo, {"docs/extra.md": "новый документ\n"})
    lines = test_select.observe(git_repo, _report(tmp_path / "failed.json"), base="main", run=RUN)
    assert lines[0] == "селектор выбрал бы 3 из 3 файлов; упавшие вне выбора: []"
    assert lines[1] == ("изменено файлов от merge-base с main: 2; полный набор: "
                        "docs/extra.md: файл вне карты — его не читает ни один тест")


@pytest.mark.parametrize("kind", ["нет файла", "пустой", "битый", "без отметки", "None"])
def test_observe_without_a_started_session_is_one_line_and_builds_nothing(git_repo, monkeypatch, kind):
    """Отчёта нет или отметки начала сессии в нём нет: pytest не стартовал или отчёт не дошёл — одна строка
    «отчёта нет», без diff и карты. «Упавшие вне выбора: []» из этого не следует."""
    text = {"пустой": "", "битый": "{", "без отметки": '{"failed": []}'}.get(kind)
    report = None
    if kind != "None":
        report = git_repo / "failed.json"
        if text is not None:
            report.write_text(text, encoding="utf-8")
    monkeypatch.setattr(test_select, "_changed", lambda *a, **k: pytest.fail("diff без старта pytest"))
    monkeypatch.setattr(test_select.Graph, "build", lambda *a, **k: pytest.fail("карта без старта pytest"))
    assert test_select.observe(git_repo, str(report) if report else None, base="main", run=RUN) == [test_select.NO_REPORT]


def test_observe_with_a_session_cut_short_is_one_line(git_repo, tmp_path, monkeypatch):
    """Отметка есть, итога нет: сессию оборвали (срок, отмена, падение) — наблюдать нечего, карта не строится.
    Отметка прогона своя: чужой оборванный отчёт отвергается раньше (FOREIGN)."""
    report = _report(tmp_path / "failed.json", unfinished=True)
    monkeypatch.setattr(test_select.Graph, "build", lambda *a, **k: pytest.fail("карта оборванной сессии"))
    assert test_select.observe(git_repo, report, base="main", run=RUN) == [test_select.UNFINISHED]


@pytest.mark.parametrize("written", [("78", "1"), ("77", "2"), None], ids=["чужой-прогон", "чужая-попытка", "без-отметки"])
@pytest.mark.parametrize("finished", [True, False], ids=["итог-есть", "оборван"])
def test_observe_rejects_a_report_written_in_another_run_with_one_line(git_repo, tmp_path, monkeypatch, written, finished):
    """Файл на месте, но написан в другом прогоне или другой его попытке (отчёт прошлого запуска на этом же
    раннере, артефакт не того прогона), либо отметки прогона в нём нет: одна строка «отчёт не от этого прогона»,
    без diff и карты — итог в нём есть или сессия оборвана. «Упавшие вне выбора: []» из чужого не следует."""
    _no_diff_no_map(monkeypatch)
    report = _report(tmp_path / "failed.json", "tests/test_a.py::test_value", run=written, unfinished=not finished)
    assert test_select.observe(git_repo, report, base="main", run=RUN) == [test_select.FOREIGN]


def test_observe_says_one_line_when_the_head_is_already_in_the_base(git_repo, tmp_path, monkeypatch):
    """Наблюдение идёт после завершения ci.yml (workflow_run), а слияние — сразу за зелёным check: head может
    уже быть в main, и тогда merge-base — сам head, diff пуст. «Селектор выбрал бы 0 файлов» из этого не
    следует — одна строка, без карты. Коммит base на момент запуска (его даёт событие) возвращает прежний diff."""
    git = lambda *a: subprocess.run(["git", *a], cwd=git_repo, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    base = git("rev-parse", "main")
    subprocess.run(["git", "checkout", "-q", "main"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "merge", "-q", "--no-ff", "feature"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-q", "--detach", "feature"], cwd=git_repo, check=True, capture_output=True)  # как чекаут head_sha
    report = _report(tmp_path / "failed.json", "tests/test_a.py::test_value", "tests/test_b.py::test_data")
    monkeypatch.setattr(test_select.Graph, "build", lambda *a, **k: pytest.fail("карта при пустом diff"))
    assert test_select.observe(git_repo, report, base="main", run=RUN) == [test_select.MERGED.format("main")]
    monkeypatch.undo()
    assert test_select.observe(git_repo, report, base=base, run=RUN) == [
        "селектор выбрал бы 1 из 3 файлов; упавшие вне выбора: ['tests/test_b.py']",
        f"изменено файлов от merge-base с {base}: 1"]


@pytest.mark.parametrize("errors,code,expected", [
    (["tests/test_broken.py"], 2, "наблюдение неполно: ошибки сбора: tests/test_broken.py"),
    ([], 5, "наблюдение неполно: pytest завершился с кодом 5"),
    ([], 3, "наблюдение неполно: pytest завершился с кодом 3; упавшие вне выбора: ['tests/test_b.py']"),
], ids=["сбор", "пустой-набор", "внутренняя"])
def test_observe_says_when_the_run_did_not_get_through_the_tests(git_repo, tmp_path, errors, code, expected):
    """Красный pytest без отчётов по тестам (ошибки сбора, пустой набор, внутренняя ошибка) — «наблюдение
    неполно» с причиной, а не «упавшие вне выбора: []»."""
    nodeids = ["tests/test_a.py::test_value", "tests/test_b.py::test_data"] if code == 3 else []
    report = _report(tmp_path / "failed.json", *nodeids, errors=errors, exitstatus=code)
    lines = test_select.observe(git_repo, report, base="main", run=RUN)
    assert lines[0] == f"селектор выбрал бы 1 из 3 файлов; {expected}"
    assert lines[1] == "изменено файлов от merge-base с main: 1"


@pytest.mark.parametrize("data", [
    '{"run_id": "77", "run_attempt": "1", "started": true, "failed": "tests/test_a.py::test_value", "collect_errors": [], "exitstatus": 1}',
    '{"run_id": "77", "run_attempt": "1", "started": true, "failed": [], "collect_errors": [], "exitstatus": "1"}',
    '{"run_id": "77", "run_attempt": "1", "started": true, "failed": [], "collect_errors": []}',
])
def test_observe_with_a_finished_report_of_the_wrong_shape_is_an_exception(git_repo, data):
    """Итог есть, но он не похож на отчёт плагина: исключение вызывающему — «ничего не упало» из него не следует.
    Отметка прогона своя: иначе отчёт отвергнут раньше разбора итога."""
    report = git_repo / "failed.json"
    report.write_text(data, encoding="utf-8")
    with pytest.raises(ValueError, match="отчёт"):
        test_select.observe(git_repo, str(report), base="main", run=RUN)


def test_observe_error_is_an_exception_for_the_caller_to_warn(repo, tmp_path):
    with pytest.raises(test_select.SelectError, match="merge-base"):
        test_select.observe(repo, _report(tmp_path / "failed.json"), base="main", run=RUN)  # не git-репозиторий


# --- плагин pytest: кто упал в полном прогоне ----------------------------------------------------------------

PLUGIN_ARGS = ("-p", "tools.test_select")


def _run_pytest(targets, *extra, **env) -> subprocess.CompletedProcess:
    """Настоящий pytest в подпроцессе: тот же интерпретатор, каталог и окружение, что у run_tests.py.
    Переменную отчёта гасим: под прогоном с наблюдением она досталась бы вложенному pytest. Отметку прогона
    тоже: в CI тесты наследуют GITHUB_RUN_ID и GITHUB_RUN_ATTEMPT, а отчёт без них — без отметки."""
    environ = {**os.environ, "PYTHONPATH": ".", "PYTEST_ADDOPTS": "", "PYTEST_PLUGINS": "",
               test_select.FAILED_ENV: "", **dict.fromkeys(test_select.RUN_ENV, ""), **env}
    return subprocess.run([sys.executable, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider", *extra],
                          cwd=ROOT, env=environ, capture_output=True, text=True)


@pytest.fixture()
def suites(tmp_path):
    green = tmp_path / "test_green.py"
    green.write_text("def test_ok():\n    assert 1\n", encoding="utf-8")
    red = tmp_path / "test_red.py"
    red.write_text("import pytest\n\n\ndef test_fail():\n    assert 0\n\n\n"
                   "@pytest.mark.parametrize('x', [1, 2])\ndef test_bad(x):\n    raise ValueError(x)\n", encoding="utf-8")
    return str(green), str(red)


@pytest.mark.parametrize("target,code", [("green", 0), ("red", 1)])
def test_plugin_never_changes_pytest_exit_code_even_when_the_report_is_unwritable(suites, tmp_path, target, code):
    """Отчёт нельзя записать (родитель — обычный файл): код возврата pytest тот же, что без плагина,
    и для зелёного, и для красного набора."""
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("", encoding="utf-8")
    path = suites[0 if target == "green" else 1]
    plain = _run_pytest([path])
    watched = _run_pytest([path], *PLUGIN_ARGS, **{test_select.FAILED_ENV: str(blocked / "failed.json")})
    assert plain.returncode == watched.returncode == code, (plain.stdout, watched.stdout, watched.stderr)
    assert not [line for line in watched.stdout.splitlines() if "INTERNALERROR" in line]


def test_plugin_writes_the_failed_nodeids_and_the_exit_status_only_where_told(suites, tmp_path):
    """Каталог под отчёт плагин заводит сам: место в RUNNER_TEMP фиксированное, и его никто не создаёт заранее."""
    report = tmp_path / "watch" / "failed.json"
    assert not report.parent.exists()
    proc = _run_pytest(list(suites), *PLUGIN_ARGS, **{test_select.FAILED_ENV: str(report)})
    assert proc.returncode == 1
    data = json.loads(report.read_text(encoding="utf-8"))  # nodeid относительно rootdir pytest
    assert sorted(data) == ["collect_errors", "exitstatus", "failed", "started"]
    assert data["started"] is True and data["collect_errors"] == [] and data["exitstatus"] == 1
    assert [nodeid[nodeid.index("test_red.py"):] for nodeid in data["failed"]] == [
        "test_red.py::test_bad[1]", "test_red.py::test_bad[2]", "test_red.py::test_fail"]
    assert [p.name for p in report.parent.iterdir()] == ["failed.json"]  # временный файл заменён, не оставлен
    _run_pytest(list(suites), *PLUGIN_ARGS)  # переменной нет — плагин молчит и ничего не создаёт
    assert [p.name for p in report.parent.iterdir()] == ["failed.json"]


def _suite(folder, files):
    """Набор в своём каталоге: pytest с rootdir там же, nodeid в отчёте получаются относительными,
    как в полном прогоне CI."""
    _write(folder, files)
    return [str(folder), "--rootdir", str(folder), "--confcutdir", str(folder)]


@pytest.mark.parametrize("env,mark", [
    ({}, {"started": True}),
    ({"GITHUB_RUN_ID": "1658821493", "GITHUB_RUN_ATTEMPT": "2"},
     {"run_id": "1658821493", "run_attempt": "2", "started": True}),
    ({"GITHUB_RUN_ID": "1658821493"}, {"started": True}),
], ids=["вне-Actions", "Actions", "только-run-id"])
def test_plugin_marks_the_session_start_and_the_mark_survives_a_cut_session(tmp_path, env, mark):
    """Отметка начала пишется в начале сессии и заменой файла: сессию оборвали до итога — в отчёте одна
    отметка, по ней наблюдение видит, что pytest стартовал, но не дошёл до конца. Отметка прогона — значения
    GITHUB_RUN_ID и GITHUB_RUN_ATTEMPT строками, только обе вместе (одна без другой — не отметка) — стоит уже
    в ней: оборванный отчёт тоже обязан быть отчётом этого прогона."""
    report = tmp_path / "watch" / "failed.json"
    report.parent.mkdir()
    suite = _suite(tmp_path / "suite", {
        "conftest.py": "import os\n\n\ndef pytest_collection_finish(session):\n    os._exit(9)\n",
        "test_x.py": "def test_ok():\n    assert 1\n",
    })
    proc = _run_pytest(suite, *PLUGIN_ARGS, **{test_select.FAILED_ENV: str(report), **env})
    assert proc.returncode == 9
    assert json.loads(report.read_text(encoding="utf-8")) == mark


def test_plugin_stamps_its_report_with_the_run_so_the_observation_tells_it_from_another(git_repo, suites, tmp_path):
    """Настоящий отчёт плагина: в итоге те же run_id и run_attempt, что в отметке начала. Наблюдение читает его
    за тот же прогон и ту же попытку; для другой попытки того же прогона — одна строка «отчёт не от этого
    прогона»: повторный прогон не должен счесть отчёт первой попытки своим."""
    report = tmp_path / "watch" / "failed.json"
    _run_pytest(list(suites), *PLUGIN_ARGS,
                **{test_select.FAILED_ENV: str(report), "GITHUB_RUN_ID": "1658821493", "GITHUB_RUN_ATTEMPT": "2"})
    lines = test_select.observe(git_repo, str(report), base="main", run=("1658821493", "2"))
    assert lines[0].startswith("селектор выбрал бы 1 из 3 файлов; упавшие вне выбора: [")
    assert lines[1] == "изменено файлов от merge-base с main: 1"
    for other in (("1658821493", "1"), ("1658821494", "2"), RUN):
        assert test_select.observe(git_repo, str(report), base="main", run=other) == [test_select.FOREIGN]


def test_plugin_reports_collection_errors_so_the_observation_says_it_is_incomplete(git_repo, tmp_path):
    """Модуль не импортируется на сборе: pytest код 2, тесты не шли, отчётов по ним нет. Наблюдение говорит
    «наблюдение неполно: ошибки сбора», а не «упавшие вне выбора: []»."""
    report = tmp_path / "watch" / "failed.json"
    report.parent.mkdir()
    suite = _suite(tmp_path / "suite", {
        "tests/test_ok.py": "def test_ok():\n    assert 1\n",
        "tests/test_broken.py": "import no_such_module_at_collection\n",
    })
    proc = _run_pytest([str(tmp_path / "suite" / "tests"), *suite[1:]], *PLUGIN_ARGS,
                       **{test_select.FAILED_ENV: str(report),
                          **dict(zip(test_select.RUN_ENV, RUN))})
    assert proc.returncode == 2
    assert json.loads(report.read_text(encoding="utf-8")) == {
        **STAMP, "started": True, "failed": [], "collect_errors": ["tests/test_broken.py"], "exitstatus": 2}
    lines = test_select.observe(git_repo, str(report), base="main", run=RUN)
    assert lines == ["селектор выбрал бы 1 из 3 файлов; наблюдение неполно: ошибки сбора: tests/test_broken.py",
                     "изменено файлов от merge-base с main: 1"]


# --- run_tests.py: обязательный шаг — только pytest с плагином; отчёт — артефакт для другого workflow ------------
#
# Обязательный шаг (.github/checks/run_tests.py) гоняет весь набор и говорит плагину, куда писать отчёт упавших
# (TEST_SELECT_REPORT — фиксированное место в RUNNER_TEMP, его же ci.yml даёт шагу-артефакту, а workflow
# test-select-shadow.yml — шагу наблюдения). Читает отчёт отдельный workflow (.github/checks/observe_test_select.py):
# в обязательном прогоне от наблюдения — плагин в команде pytest, шаг уборки отчёта перед этим скриптом и
# выгрузка отчёта после него.

DIRS = ["install/tests", "orchestration/tests", "tests", "tools/tests", "tools/hw-run/tests", "tools/memory/tests", "tools/scanner"]
FAULT = ["-o", "faulthandler_timeout=900"]  # 650: зависший тест дольше 15 минут печатает стеки всех потоков
PLACE = "test-select/failed.json"  # под RUNNER_TEMP: одно место для задания tests и для задания наблюдения
STALE = '{"started": true, "failed": ["tests/test_old.py::test_x"], "collect_errors": [], "exitstatus": 1}'
CLEAN = "Убрать отчёт прошлого прогона"  # шаг обоих workflow перед читателем или писателем отчёта


def _run_step(file, job, name, runner_temp):
    """Шаг workflow дословно, как его выполнит bash раннера: RUNNER_TEMP — каталог этого «раннера»."""
    workflow = yaml.safe_load((ROOT / ".github/workflows" / file).read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"][job]["steps"] if s.get("name") == name)
    subprocess.run(["bash", "-c", step["run"]], check=True, capture_output=True,
                   env=dict(os.environ, RUNNER_TEMP=str(runner_temp)))


@pytest.fixture()
def gate(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "orchestration"))
    monkeypatch.chdir(ROOT)
    import hw_permit
    monkeypatch.setitem(hw_permit.SLOTS, "tests", hw_permit.SLOTS["tests"])
    summary = tmp_path / "summary.md"
    env_file = tmp_path / "github-env"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_ENV", str(env_file))  # путь отчёта сюда больше не уходит: проверяем, что файл не создан
    # Отметку прогона гасим: в CI тесты наследуют GITHUB_RUN_ID и GITHUB_RUN_ATTEMPT, а плагин в подпроцессе
    # поставил бы её в отчёт (ставит её тест явно — test_exchange_…).
    for key in ("RUNNER_TEMP", test_select.FAILED_ENV, test_select.REPORT_ENV, *test_select.RUN_ENV):
        monkeypatch.delenv(key, raising=False)
    return hw_permit, summary, env_file


@pytest.fixture()
def place(gate, monkeypatch):
    """Место отчёта, как его задаёт ci.yml шагу pytest: <RUNNER_TEMP>/test-select/failed.json."""
    report = gate[1].parent / "runner-temp" / PLACE
    monkeypatch.setenv(test_select.REPORT_ENV, str(report))
    return report


_STEP_TIMING = re.compile(r"### Время шага tests\n\n\| ожидание hw_permit \| pytest \| исход \|\n"
                          r"\|---\|---\|---\|\n\| [^\n]* \|\n")


def _run_gate(gate, monkeypatch, rc, ci=True, not_run=False, event="pull_request", run=None):
    """Прогон run_tests.py с подменённым запуском pytest: (rc, сводка, [команды], [путь отчёта плагина]).
    run — свой запуск вместо записи команды (fake)."""
    hw_permit, summary, _ = gate
    calls = []

    def fake(kind, cmd, **kw):
        calls.append((list(cmd), os.environ.get(test_select.FAILED_ENV)))
        return rc, not_run

    monkeypatch.setattr(hw_permit, "run_result", run or fake)
    for key in ("GITHUB_ACTIONS", "GITHUB_EVENT_NAME", "PYTEST_CURRENT_TEST"):
        monkeypatch.delenv(key, raising=False)
    if ci:  # под pytest наблюдение выключено; проверяющим его тестам нужно включить явно
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(RUN_TESTS), run_name="__main__")
    text = summary.read_text(encoding="utf-8") if summary.is_file() else ""
    # Строка времени шага (#650) — по одной на запуск скрипта (сводка общая на тест, запусков бывает
    # несколько; её нет, если шаг отказал до слота). Наблюдение к ней отношения не имеет — вырезаем только
    # эти блоки, остальное в сводке обязано быть пустым. Что строка пишется после запуска, проверяет
    # orchestration/tests/test_run_tests_not_run.py.
    text = _STEP_TIMING.sub("", text)
    return exc.value.code, text, [cmd for cmd, _ in calls], [report for _, report in calls]


def _run_observe(gate, monkeypatch, report=None, run=RUN, head=None, base=None):
    """Задание наблюдения с тем входом, что даёт ему workflow (TEST_SELECT_REPORT; номер и попытка прогона, чей
    артефакт скачан; каталог дерева head и коммит основания — необязательные): (rc, сводка). Сводка у задания
    наблюдения своя: другое задание, другой раннер. Переменные скрипта чисты, пока тест их не задал."""
    summary = gate[1].with_name("shadow-summary.md")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    for name in (*observe.RUN_ENV, observe.HEAD_ENV, observe.BASE_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in zip(observe.RUN_ENV, run or ("", "")):
        monkeypatch.setenv(name, value)
    for name, value in ((observe.HEAD_ENV, head), (observe.BASE_ENV, base)):
        if value is not None:
            monkeypatch.setenv(name, value)
    if report is None:
        monkeypatch.delenv(test_select.REPORT_ENV, raising=False)
    else:
        monkeypatch.setenv(test_select.REPORT_ENV, report)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(OBSERVE), run_name="__main__")
    return exc.value.code, summary.read_text(encoding="utf-8") if summary.is_file() else ""


def _no_diff_no_map(monkeypatch):
    """Ни diff, ни карты: шаг, который их попросит, падает тестом."""
    monkeypatch.setattr(test_select, "_changed", lambda *a, **k: pytest.fail("diff без необходимости"))
    monkeypatch.setattr(test_select.Graph, "build", lambda *a, **k: pytest.fail("карта без необходимости"))


def _no_observe(monkeypatch):
    monkeypatch.setattr(test_select, "observe", lambda *a, **k: pytest.fail("наблюдение в обязательном шаге"))


def _pytest_part(cmd) -> list:
    """Аргументы после `pytest` — как их видит запуск."""
    return cmd[cmd.index("pytest") + 1:]


def test_mandatory_step_runs_only_pytest_with_the_plugin_and_relays_the_report_place(gate, monkeypatch, place):
    """Обязательный шаг: прежняя команда pytest плюс плагин, код возврата — от pytest; ни наблюдения, ни карты,
    ни записи в GITHUB_ENV. Путь отчёта достаётся только окружению pytest; каталог под отчёт шаг не заводит —
    его заводит сам плагин."""
    _no_diff_no_map(monkeypatch)
    _no_observe(monkeypatch)
    code, summary, calls, reports = _run_gate(gate, monkeypatch, 0)
    assert code == 0 and summary == ""
    assert _pytest_part(calls[0]) == [*DIRS, *FAULT, "-q", *PLUGIN_ARGS]  # ни --junitxml, ни другого в обязательной команде
    assert reports == [str(place)] and not gate[2].exists()
    assert not place.parent.exists() and test_select.FAILED_ENV not in os.environ  # переменная снята в finally


@pytest.mark.parametrize("ci, event", [(True, "pull_request"), (True, "push"), (False, "pull_request")])
def test_script_gives_back_the_plugin_variable_it_found(gate, monkeypatch, place, ci, event):
    """Аудит П10, 28.11: проверки запускают run_tests.py через runpy внутри полного набора CI, где переменная
    плагина уже задана обрамляющему pytest. Скрипт снимал её в finally, и плагин полного набора не мог записать
    итог сессии — в отчёте оставалась одна отметка начала, наблюдение на каждом PR: «сессия не завершилась».
    Чужое значение скрипт возвращает как было; без своего наблюдения плагин в команду не добавляет."""
    _no_diff_no_map(monkeypatch)
    _no_observe(monkeypatch)
    outer = str(gate[1].parent / "outer" / "failed.json")
    monkeypatch.setenv(test_select.FAILED_ENV, outer)
    code, _, calls, reports = _run_gate(gate, monkeypatch, 0, ci=ci, event=event)
    assert code == 0 and os.environ.get(test_select.FAILED_ENV) == outer
    if ci and event == "pull_request":
        assert reports == [str(place)] and _pytest_part(calls[0])[-2:] == list(PLUGIN_ARGS)
    else:
        assert reports == [outer] and _pytest_part(calls[0]) == [*DIRS, *FAULT, "-q"]


def test_mandatory_script_leaves_the_report_place_alone(gate, monkeypatch, place):
    """Уборка отчёта прошлого запуска — шаг workflow перед скриптом, а не код скрипта: одно место решения.
    Скрипт это место только называет плагину; файл, оставленный на месте, он не трогает ни на каком своём пути."""
    place.parent.mkdir(parents=True)
    place.write_text(STALE, encoding="utf-8")
    code, _, calls, reports = _run_gate(gate, monkeypatch, 0)
    assert code == 0 and reports == [str(place)] and _pytest_part(calls[0])[-2:] == list(PLUGIN_ARGS)
    assert place.read_text(encoding="utf-8") == STALE


def _tiny(suite, seen=None):
    """Запуск вместо hw_permit.run_result: настоящий pytest с плагином на крошечном наборе вместо полного —
    -q и плагин берёт из команды, которую собрал обязательный шаг (её хвост пишется в seen)."""
    def run(kind, cmd, **kw):
        if seen is not None:
            seen.append((cmd[cmd.index("-q"):], os.environ.get(test_select.FAILED_ENV)))
        proc = subprocess.run([sys.executable, "-m", "pytest", str(suite), "-p", "no:cacheprovider",
                               *cmd[cmd.index("-q"):]],
                              cwd=ROOT, env=dict(os.environ, PYTEST_ADDOPTS="", PYTEST_PLUGINS=""),
                              capture_output=True, text=True)
        return proc.returncode, False
    return run


def test_report_really_lands_where_the_workflow_said(gate, monkeypatch, place, tmp_path):
    """От начала до конца: обязательный шаг собрал окружение — настоящий pytest с плагином пишет отчёт ровно
    в место из TEST_SELECT_REPORT и сам заводит под него каталог (набор — крошечный, вместо полного)."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_ok.py").write_text("def test_ok():\n    assert 1\n", encoding="utf-8")

    seen = []
    code, summary, calls, _ = _run_gate(gate, monkeypatch, 0, run=_tiny(suite, seen))  # -q и плагин — как их собрал шаг
    assert code == 0 and summary == "" and calls == []
    assert seen == [(["-q", *PLUGIN_ARGS], str(place))]
    assert json.loads(place.read_text(encoding="utf-8")) == {
        "started": True, "failed": [], "collect_errors": [], "exitstatus": 0}


@pytest.mark.parametrize("rc,not_run,summary", [
    (0, False, ""), (1, False, ""), (2, False, ""), (124, False, ""), (124, True, "### NOT-RUN\n"),
], ids=["0", "1", "2", "124-тестов", "слот"])
def test_mandatory_step_never_observes_whatever_pytest_returned(gate, monkeypatch, place, rc, not_run, summary):
    """Наблюдения в обязательном шаге нет при любом итоге pytest: от него не зависят ни код, ни сводка, ни время."""
    _no_diff_no_map(monkeypatch)
    _no_observe(monkeypatch)
    code, text, calls, reports = _run_gate(gate, monkeypatch, rc, not_run=not_run)
    assert code == rc and text.startswith(summary) and "селектор" not in text
    assert reports == [str(place)]
    assert _pytest_part(calls[0]) == [*DIRS, *FAULT, "-q", *PLUGIN_ARGS]


@pytest.mark.parametrize("breakage", ["place-missing", "plugin-would-not-load"])
def test_when_the_plugin_cannot_be_attached_the_command_is_unchanged(gate, monkeypatch, capsys, place, breakage):
    """Место отчёта не задано или плагин не загрузится — команда прежняя, наблюдения нет, предупреждение —
    фиксированный текст. Место шаг не знает и не трогает."""
    _no_observe(monkeypatch)
    if breakage == "place-missing":
        monkeypatch.delenv(test_select.REPORT_ENV)
        place.parent.mkdir(parents=True)
        place.write_text("чужой итог", encoding="utf-8")
    else:
        monkeypatch.setattr(sys, "executable", str(gate[1].parent / "no-such-python"))
    code, summary, cmds, reports = _run_gate(gate, monkeypatch, 1)
    assert code == 1 and summary == "" and reports == [None] and not gate[2].exists()
    assert _pytest_part(cmds[0]) == [*DIRS, *FAULT, "-q"]
    assert "warning:" in capsys.readouterr().err
    if breakage == "place-missing":
        assert place.read_text(encoding="utf-8") == "чужой итог"
    else:
        assert not place.exists()


def test_selector_is_skipped_outside_ci_and_the_pytest_command_is_unchanged(gate, monkeypatch, place):
    _no_observe(monkeypatch)
    for ci, event in ((False, "pull_request"), (True, "push")):  # вне CI и не для pull_request
        code, summary, calls, reports = _run_gate(gate, monkeypatch, 0, ci=ci, event=event)
        assert code == 0 and summary == "" and reports == [None] and not gate[2].exists()
        assert _pytest_part(calls[0]) == [*DIRS, *FAULT, "-q"]
    assert test_select.FAILED_ENV not in os.environ


def test_selector_is_off_while_the_script_itself_runs_under_pytest(gate, monkeypatch, place):
    """Соседние проверки run_tests.py наследуют переменные CI и место отчёта: при них команда pytest прежняя."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    _no_observe(monkeypatch)
    monkeypatch.setattr(gate[0], "run_result", lambda kind, cmd, **kw: (0, False))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(RUN_TESTS), run_name="__main__")
    assert exc.value.code == 0 and test_select.FAILED_ENV not in os.environ and not gate[2].exists()


def test_mandatory_step_messages_are_fixed_text_without_paths_and_values(gate, monkeypatch, capsys, tmp_path):
    """Предупреждения и ошибки обязательного шага — фиксированный текст: ни путей, ни исходного значения
    переменной окружения (оно могло быть чем угодно, а stderr шага читают все, у кого есть доступ к прогону)."""
    monkeypatch.setenv("HW_PERMIT_URGENT", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_RUNTIME_S", "not-a-number-7f3a")
    code, _, calls, _ = _run_gate(gate, monkeypatch, 0)
    err = capsys.readouterr().err
    assert code == 2 and calls == []
    assert "HW_PERMIT_MAX_RUNTIME_S" in err and "not-a-number-7f3a" not in err
    monkeypatch.delenv("HW_PERMIT_URGENT")
    monkeypatch.delenv("HW_PERMIT_MAX_RUNTIME_S")
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("", encoding="utf-8")
    secret = str(blocked / "test-select-7f3a" / "failed.json")
    monkeypatch.setenv(test_select.REPORT_ENV, secret)  # внутри обычного файла: плагину сюда не записать
    code, _, calls, reports = _run_gate(gate, monkeypatch, 1)
    err = capsys.readouterr().err
    assert code == 1 and reports == [secret] and PLUGIN_ARGS[0] in _pytest_part(calls[0])  # записать отчёт — забота плагина
    assert "7f3a" not in err
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))  # каталог: запись невозможна
    monkeypatch.setattr(gate[0], "run_result", lambda kind, cmd, **kw: (124, True))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(RUN_TESTS), run_name="__main__")
    err = capsys.readouterr().err
    assert exc.value.code == 124 and "NOT-RUN" in err
    assert "GITHUB_STEP_SUMMARY не записан" in err and str(tmp_path) not in err


# --- .github/checks/observe_test_select.py: отдельный workflow, код базы, дерево head — данные ------------------

SHADOW = ROOT / ".github/workflows/test-select-shadow.yml"  # workflow наблюдения: workflow_run после ci.yml
SHADOW_JOB = "test-select-shadow"


@pytest.mark.parametrize("given,seen", [
    ({}, (ROOT, "origin/main")),  # переменных нет (скрипт запущен вручную): дерево чекаута скрипта, ветка main
    ({"head": "/data/head", "base": "b" * 40}, (Path("/data/head"), "b" * 40)),  # из workflow: каталог head и коммит основания
], ids=["без-переменных", "из-workflow"])
def test_observe_step_writes_the_lines_it_is_given_and_returns_zero(gate, monkeypatch, place, given, seen):
    lines = ["селектор выбрал бы 2 из 3 файлов; упавшие вне выбора: []",
             "изменено файлов от merge-base с origin/main: 1"]
    calls = []

    def observe_it(root, report, base, run):
        calls.append((root, report, base, run))
        return lines

    monkeypatch.setattr(test_select, "observe", observe_it)
    code, text = _run_observe(gate, monkeypatch, str(place), **given)
    assert code == 0 and text == "\n".join(lines) + "\n"
    assert calls == [(seen[0], str(place), seen[1], RUN)]  # дерево, отчёт, основание и прогон — из переменных workflow


def test_observe_step_failure_is_one_fixed_text_warning_and_zero_rc(gate, monkeypatch, capsys):
    """Наблюдение сломалось: код 0, в stderr и сводке фиксированный текст с именем исключения — без путей
    и значений."""

    def boom(root, report, base, run):
        raise OSError("Permission denied", "/secret/place/failed.json")

    monkeypatch.setattr(test_select, "observe", boom)
    code, text = _run_observe(gate, monkeypatch, "/secret/place/failed.json")
    err = capsys.readouterr().err
    assert code == 0
    assert err == "warning: селектор тестов не посчитан (OSError)\n"
    assert text == "предупреждение: селектор не посчитан: ошибка наблюдения (OSError)\n"
    assert "secret" not in err + text


def test_observe_step_without_a_report_touches_neither_git_nor_map(gate, monkeypatch):
    _no_diff_no_map(monkeypatch)
    code, text = _run_observe(gate, monkeypatch)
    assert code == 0 and text == test_select.NO_REPORT + "\n"


@pytest.mark.parametrize("written", [("78", "1"), ("77", "2"), None], ids=["чужой-прогон", "чужая-попытка", "без-отметки"])
def test_observe_step_rejects_a_report_of_another_run_without_git_or_map(gate, monkeypatch, tmp_path, written):
    """Скачанный файл — отчёт другого прогона, другой попытки или без отметки (плагин старой версии, локальный
    прогон): одна строка «отчёт не от этого прогона», код 0, без diff и карты. Прогон, чей это должен быть
    отчёт, workflow называет переменными TEST_SELECT_RUN_ID и TEST_SELECT_RUN_ATTEMPT — не GITHUB_RUN_ID
    своего прогона: у наблюдения он другой."""
    _no_diff_no_map(monkeypatch)
    report = _report(tmp_path / "failed.json", "tests/test_a.py::test_value", run=written)
    code, text = _run_observe(gate, monkeypatch, report)
    assert code == 0 and text == test_select.FOREIGN + "\n"


def test_observe_step_runs_from_a_clean_interpreter(gate, tmp_path):
    """Настоящий подпроцесс, как в CI: модуль селектора скрипт находит сам — sys.modules теста здесь не помогает.
    Отчёта нет: код 0, ничего в stderr, одна строка в сводке. Чужой отчёт (другой прогон) отвергнут раньше любого
    git — по прогоне из переменных окружения workflow."""
    summary = tmp_path / "shadow.md"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary), test_select.REPORT_ENV: "/no/such/failed.json"}
    proc = subprocess.run([sys.executable, str(OBSERVE)], cwd=ROOT, capture_output=True, text=True, env=env)
    assert proc.returncode == 0 and proc.stderr == "", proc.stderr
    assert summary.read_text(encoding="utf-8") == test_select.NO_REPORT + "\n"
    report = _report(tmp_path / "failed.json", "tests/test_a.py::test_value", run=("78", "1"))
    summary.unlink()
    env |= {test_select.REPORT_ENV: report, **dict(zip(observe.RUN_ENV, RUN))}
    proc = subprocess.run([sys.executable, str(OBSERVE)], cwd=ROOT, capture_output=True, text=True, env=env)
    assert proc.returncode == 0 and proc.stderr == "", proc.stderr
    assert summary.read_text(encoding="utf-8") == test_select.FOREIGN + "\n"


def test_observe_script_observes_another_tree_as_data_from_a_clean_interpreter(git_repo, tmp_path):
    """Настоящий подпроцесс, как в CI: скрипт и модуль селектора — из чекаута, где лежит скрипт (здесь это
    настоящий репозиторий — в CI default-ветка), а наблюдаемое дерево — другой каталог, который скрипт получает
    только переменной. В том дереве нет ни скрипта, ни селектора: наблюдение по нему прошло — селектор
    исполнился из чекаута скрипта, а дерево head читалось как данные. Base — коммит на момент запуска: после
    слияния (head уже в main) он даёт прежний diff, а без него — одна строка «дерево уже в base»."""
    git = lambda *a: subprocess.run(["git", *a], cwd=git_repo, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    summary = tmp_path / "shadow.md"
    env = {k: v for k, v in {**os.environ, "GITHUB_STEP_SUMMARY": str(summary),
                             test_select.REPORT_ENV: _report(tmp_path / "failed.json", "tests/test_a.py::test_value",
                                                             "tests/test_b.py::test_data"),
                             observe.HEAD_ENV: str(git_repo), **dict(zip(observe.RUN_ENV, RUN))}.items()
           if k != observe.BASE_ENV}  # переменные шага из workflow; GITHUB_RUN_ID прогона тестов роли не играет
    assert not (git_repo / "tools" / "test_select.py").exists() and not (git_repo / ".github").exists()

    def observed(**step_env):
        summary.unlink(missing_ok=True)
        proc = subprocess.run([sys.executable, str(OBSERVE)], cwd=ROOT, capture_output=True, text=True,
                              env=env | step_env)
        assert proc.returncode == 0 and proc.stderr == "", proc.stderr
        return summary.read_text(encoding="utf-8")

    lines = ["селектор выбрал бы 1 из 3 файлов; упавшие вне выбора: ['tests/test_b.py']",
             "изменено файлов от merge-base с main: 1"]
    assert observed(**{observe.BASE_ENV: "main"}) == "\n".join(lines) + "\n"
    base = git("rev-parse", "main")
    for step in (("checkout", "-q", "main"), ("merge", "-q", "--no-ff", "feature"), ("checkout", "-q", "--detach", "feature")):
        git(*step)  # PR слили до наблюдения; дерево head — как его выгружает checkout по head_sha
    assert observed(**{observe.BASE_ENV: "main"}) == test_select.MERGED.format("main") + "\n"
    assert observed(**{observe.BASE_ENV: base}) == "\n".join([lines[0], f"изменено файлов от merge-base с {base}: 1"]) + "\n"


def test_observe_step_summary_that_cannot_be_written_is_a_fixed_text_warning(gate, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(gate[1].parent))  # каталог: open падает
    monkeypatch.setattr(test_select, "observe", lambda root, report, base, run: ["строка"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(OBSERVE), run_name="__main__")
    assert exc.value.code == 0
    assert capsys.readouterr().err == "warning: GITHUB_STEP_SUMMARY не записан\n"


def test_both_steps_share_the_report_place_and_env_names():
    """Обязательный шаг сознательно не импортирует модуль селектора: имена переменных держит своими литералами —
    и они те же, что у плагина и у скрипта наблюдения. В GITHUB_ENV обязательный шаг не пишет."""
    gate_text, observe_text = RUN_TESTS.read_text(encoding="utf-8"), OBSERVE.read_text(encoding="utf-8")
    assert f'FAILED_ENV = "{test_select.FAILED_ENV}"' in gate_text
    assert f'REPORT_ENV = "{test_select.REPORT_ENV}"' in gate_text
    assert "test_select.REPORT_ENV" in observe_text
    assert '"GITHUB_ENV"' not in gate_text.split('"""', 2)[2]  # код обязательного шага переменной не называет



def test_plugin_probe_is_a_literal_import_so_the_map_sees_a_dependency_not_a_dynamic_name():
    """Зонд «загрузится ли плагин» — буквальный `import tools.test_select`: для карты селектора это
    зависимость run_tests.py от модуля, а не find_spec с вычисляемым именем (= «выбирается всегда»)."""
    text = RUN_TESTS.read_text(encoding="utf-8")
    plugin = re.search(r'^PLUGIN = "([^"]+)"', text, re.M).group(1)
    assert f'"import {plugin}"' in text and "find_spec" not in text


def test_plugin_probe_really_imports_the_plugin_in_the_same_interpreter():
    """Сам зонд — настоящий подпроцесс: код 0, ничего не печатает."""
    text = RUN_TESTS.read_text(encoding="utf-8")
    probe = re.search(r'^_PROBE = "([^"]+)"', text, re.M).group(1)
    proc = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env={**os.environ, "PYTHONPATH": "."},
                          capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout == proc.stderr == ""


def test_test_dirs_are_the_seven_directories_run_tests_runs():
    text = RUN_TESTS.read_text(encoding="utf-8")
    assert set(test_select.TEST_DIRS) == {d for d in test_select.TEST_DIRS if f'pathlib.Path("{d}").glob' in text}
    assert len(test_select.TEST_DIRS) == 7
    assert text.count('.glob("test_*.py")') == 7
    assert '"--junitxml' not in text and "junitxml=" not in text  # отчёт пишет плагин: сбой наблюдения не меняет код pytest
    code = text.split('"""', 2)[2]  # без docstring: наблюдение — не здесь
    assert not re.search(r"observe|Graph|\bimport test_select\b", code)


def test_run_tests_pytest_command_sets_faulthandler_timeout_once():
    """650: зависание одного теста дольше 15 минут — pytest печатает стеки всех потоков (faulthandler_timeout)
    и не вешает прогон молча; опция стоит ровно одна, в единственной команде pytest обязательного шага."""
    text = RUN_TESTS.read_text(encoding="utf-8")
    cmds = re.findall(r'\[sys\.executable, "-m", "pytest"[^\[\]]*\]', text)
    assert len(cmds) == 1
    assert cmds[0].count('"-o", "faulthandler_timeout=900"') == 1


# --- мелкий чекаут: origin/main нет — одна попытка принести его ------------------------------------------------


@pytest.fixture()
def origin_repo(tmp_path):
    """origin (голый) с main из пяти коммитов и feature из двух сверх него; (путь, путь клона)."""
    repo = tmp_path / "src"
    _write(repo, TREE)
    git = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    for i in range(1, 5):
        _commit(repo, {"data/x.json": f"{{\"n\": {i}}}\n"})
    git("checkout", "-q", "-b", "feature")
    _commit(repo, {"orchestration/deep/leaf.py": "import os\n\nVALUE = 2\n"})
    _commit(repo, {"data/x.json": "{\"n\": 6}\n"})
    origin = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(repo), str(origin))
    return origin, tmp_path / "work"


def _spy_git(monkeypatch):
    calls = []
    real = test_select.subprocess.run

    def spy(argv, **kwargs):
        calls.append((list(argv), kwargs.get("timeout")))
        return real(argv, **kwargs)

    monkeypatch.setattr(test_select.subprocess, "run", spy)
    return calls


FETCH = ["git", "fetch", "--no-tags", "--depth=200", "origin", "main"]


def test_shallow_checkout_without_origin_main_gets_one_fetch_and_then_the_observation(origin_repo, monkeypatch, tmp_path):
    """Мелкий клон одной ветки: origin/main нет. Одна попытка `git fetch --no-tags --depth=200 origin main`
    с таймаутом 60 с — и строка наблюдения на месте, без исключения."""
    origin, work = origin_repo
    git = lambda *a: subprocess.run(["git", *a], cwd=work, check=True, capture_output=True)  # noqa: E731
    subprocess.run(["git", "clone", "-q", "--depth", "3", "--single-branch", "--branch", "feature",
                    f"file://{origin}", str(work)], check=True, capture_output=True)
    git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")  # как настраивает actions/checkout
    calls = _spy_git(monkeypatch)
    lines = test_select.observe(work, _report(tmp_path / "failed.json"), base="origin/main", run=RUN)
    assert [c for c in calls if c[0][1] == "fetch"] == [(FETCH, 60)]
    assert lines[0] == "селектор выбрал бы 2 из 3 файлов; упавшие вне выбора: []"
    assert lines[1] == "изменено файлов от merge-base с origin/main: 2"


def test_unreachable_origin_is_one_warning_line_and_still_one_fetch(origin_repo, monkeypatch, tmp_path):
    origin, work = origin_repo
    subprocess.run(["git", "clone", "-q", "--depth", "3", "--single-branch", "--branch", "feature",
                    f"file://{origin}", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "set-url", "origin", str(origin.with_name("gone.git"))],
                   cwd=work, check=True, capture_output=True)
    calls = _spy_git(monkeypatch)
    lines = test_select.observe(work, _report(tmp_path / "failed.json"), base="origin/main", run=RUN)
    assert [c for c in calls if c[0][1] == "fetch"] == [(FETCH, 60)]
    assert lines == ["предупреждение: селектор не посчитан: merge-base с origin/main недоступен, "
                     "однократный fetch не помог"]


def test_base_that_is_not_a_remote_branch_is_not_fetched(git_repo, tmp_path):
    with pytest.raises(test_select.SelectError, match="no-such-ref"):
        test_select.observe(git_repo, _report(tmp_path / "failed.json"), base="no-such-ref", run=RUN)


NO_HISTORY = "предупреждение: селектор не посчитан: нет истории для сравнения с {}"


def test_shallow_checkout_without_a_common_ancestor_gets_one_fetch_and_one_line(origin_repo, monkeypatch, tmp_path):
    """Мелкий клон одной ветки глубиной 1: после единственного fetch общей истории с main нет — одна строка
    «нет истории для сравнения», а не «fetch не помог», и без вторых попыток."""
    origin, work = origin_repo
    subprocess.run(["git", "clone", "-q", "--depth", "1", "--single-branch", "--branch", "feature",
                    f"file://{origin}", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"],
                   cwd=work, check=True, capture_output=True)  # как настраивает actions/checkout
    calls = _spy_git(monkeypatch)
    lines = test_select.observe(work, _report(tmp_path / "failed.json"), base="origin/main", run=RUN)
    assert [c for c in calls if c[0][1] == "fetch"] == [(FETCH, 60)]
    assert sum(1 for c in calls if c[0][1] == "merge-base") == 2  # до fetch и после него — и всё
    assert lines == [NO_HISTORY.format("origin/main")]


def test_commit_outside_the_history_of_the_base_is_one_line_without_any_fetch(git_repo, monkeypatch, tmp_path):
    """Ветка без общего предка с base, сама base на месте: приносить нечего — одна строка, без fetch."""
    subprocess.run(["git", "checkout", "-q", "--orphan", "lonely"], cwd=git_repo, check=True, capture_output=True)
    _commit(git_repo, {"docs/lonely.md": "# ветка без предка\n"})
    calls = _spy_git(monkeypatch)
    lines = test_select.observe(git_repo, _report(tmp_path / "failed.json"), base="main", run=RUN)
    assert not [c for c in calls if c[0][1] == "fetch"]
    assert lines == [NO_HISTORY.format("main")]
