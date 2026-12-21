"""hw-m1: предсдаточная проверка «ошибка чтения ≠ отсутствие». Всё во временных репозиториях.

Стержневой инвариант (M1): сбой git/diff никогда не превращается в «чтений нет» с кодом 0 —
каждая такая подмен проверяется отдельным тестом (несуществующая base, заглушка diff).
"""
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import m1_check  # noqa: E402

SCANNER_SHA = hashlib.sha256((TOOLS / "m1_check.py").read_bytes()).hexdigest()

SVC = '''\
import json
import os
import subprocess
from pathlib import Path


def load(p):
    return Path(p).read_text(encoding="utf-8")


def entries(d):
    return sorted(Path(d).iterdir())


def exists(p):
    if not os.path.lexists(p):
        return ""
    return "yes"


def read_cfg(path):
    # open(path) в комментарии не считается
    with open(path, "rb") as fh:
        return fh.read()
'''

LEGACY = '''\
import os
import subprocess


def state_file(p):
    if not os.path.lexists(p):
        return ""
    with open(p) as f:
        return f.read()


def count(base):
    out = subprocess.run(["git", "rev-list", f"{base}..HEAD"], capture_output=True)
    return out.stdout
'''

SCRIPT = '''\
#!/bin/sh
set -e
count=$(git rev-list --count HEAD)
if [ -f flag ]; then
  echo present
fi
size=$(stat -c %s flag 2>/dev/null || echo 0)
names=$(ls -1 .)
content=$(cat flag)
read line < flag
gh pr list >/dev/null
'''

BIN_TOOL = '''\
#!/bin/bash
git status --short
test -d . && echo dir
'''

SVC_VERIFY = '''\
import json


def read_state(p):
    cfg = json.load(open(p))
    return cfg
'''


def line_of(text: str, needle: str) -> int:
    for number, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return number
    raise AssertionError(f"нет строки с {needle!r}")


class Repo:
    """Временный git-репозиторий с origin/main и изолированным состоянием hw-m1."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        self.path = tmp_path / "repo"
        self.state = tmp_path / "state"
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.write("seed.txt", "seed\n")
        self.commit("init")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.path, check=True,
                              capture_output=True, text=True).stdout

    def write(self, rel: str, text: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD").strip()

    def stage(self) -> None:
        self.git("add", "-A")

    def receipt_path(self, head: str) -> Path:
        return self.state / "hw-m1" / "repo" / f"{head}.json"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return Repo(tmp_path, monkeypatch)


def scan_json(repo: Repo, capsys, *extra) -> tuple[int, dict]:
    code = m1_check.main(["scan", "--repo", str(repo.path), "--json", *extra])
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def verify_json(repo: Repo, capsys, decl_text: str, tmp_path, *extra) -> tuple[int, dict, str]:
    decl = tmp_path / "decl.md"
    decl.write_text(decl_text, encoding="utf-8")
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl), "--json", *extra])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


# --- scan: находит и не находит -------------------------------------------------------------------


def test_scan_finds_python_reads_and_skips_noise(repo, capsys):
    repo.write("helper.py", "def f():\n    return open('old').read()\n")
    repo.commit("helper")
    repo.write("helper.py", "def f():\n    return 'x'\n")
    repo.write("svc.py", SVC)
    repo.write("tests/test_skip.py", "def t():\n    return open('x').read()\n")
    repo.write("pkg/tests/deep.py", "def t():\n    return open('x').read()\n")
    repo.commit("svc")

    code, data = scan_json(repo, capsys)
    assert code == 0
    assert data["scan"] == "ok"
    assert data["base_sha"] == repo.base
    operations = {(r["file"], r["line"], r["operation"]) for r in data["reads"]}
    assert ("svc.py", line_of(SVC, "read_text"), "read_text") in operations
    assert ("svc.py", line_of(SVC, "iterdir"), "iterdir") in operations
    assert ("svc.py", line_of(SVC, "os.path.lexists"), "os.path.lexists") in operations
    assert ("svc.py", line_of(SVC, "with open(path"), "open") in operations
    # удалённая строка, комментарии и tests/ не считаются
    assert not any(r["file"] == "helper.py" for r in data["reads"])
    assert not any("skip" in r["file"] or "deep" in r["file"] for r in data["reads"])
    assert not any("комментарии" in r["text"] for r in data["reads"])
    for read in data["reads"]:
        assert len(read["text"]) <= 160


def test_scan_historical_forms(repo, capsys):
    repo.write("legacy.py", LEGACY)
    repo.commit("legacy")
    code, data = scan_json(repo, capsys)
    assert code == 0
    operations = {(r["file"], r["line"], r["operation"]) for r in data["reads"]}
    # #808: os.path.lexists, вернувший False на EACCES
    assert ("legacy.py", line_of(LEGACY, "os.path.lexists"), "os.path.lexists") in operations
    # #869: ненулевой код git rev-list превратился в ноль возвратов
    assert ("legacy.py", line_of(LEGACY, "subprocess.run"), "subprocess.run") in operations


def test_scan_shell_reads(repo, capsys):
    repo.write("run.sh", SCRIPT)
    repo.write("bin/tool", BIN_TOOL)
    repo.commit("shell")
    code, data = scan_json(repo, capsys)
    assert code == 0
    shell = {(r["file"], r["line"], r["operation"]) for r in data["reads"]}
    assert ("run.sh", line_of(SCRIPT, "git rev-list"), "git") in shell
    assert ("run.sh", line_of(SCRIPT, "[ -f flag ]"), "[ -f") in shell
    assert ("run.sh", line_of(SCRIPT, "stat -c"), "stat") in shell
    assert ("run.sh", line_of(SCRIPT, "ls -1"), "ls") in shell
    assert ("run.sh", line_of(SCRIPT, "cat flag"), "cat") in shell
    assert ("run.sh", line_of(SCRIPT, "read line <"), "read") in shell
    assert ("run.sh", line_of(SCRIPT, "gh pr list"), "gh") in shell
    assert ("bin/tool", line_of(BIN_TOOL, "git status"), "git") in shell
    assert ("bin/tool", line_of(BIN_TOOL, "test -d"), "test -d") in shell
    assert not any(r["line"] == 1 for r in data["reads"])  # shebang — строка-комментарий


def test_scan_filename_with_space_and_cyrillic(repo, capsys):
    repo.write("модуль с пробелом.py", 'def f():\n    return open("x").read()\n')
    repo.write("скрипт с пробелом.sh", "#!/bin/sh\ncat file\n")
    repo.commit("weird names")
    code, data = scan_json(repo, capsys)
    assert code == 0
    files = {(r["file"], r["operation"]) for r in data["reads"]}
    assert ("модуль с пробелом.py", "open") in files
    assert ("скрипт с пробелом.sh", "cat") in files


def test_scan_no_reads_is_zero(repo, capsys):
    code, data = scan_json(repo, capsys)
    assert code == 0
    assert data["reads"] == []
    code = m1_check.main(["scan", "--repo", str(repo.path)])
    assert code == 0
    assert "чтений внешнего состояния: 0" in capsys.readouterr().out


def test_scan_worktree_mode(repo, capsys):
    repo.write("svc.py", SVC)
    repo.stage()
    code, data = scan_json(repo, capsys, "--worktree")
    assert code == 0
    assert data["head_sha"] == "worktree"
    assert data["base_sha"] == repo.base
    assert any(r["file"] == "svc.py" and r["operation"] == "open" for r in data["reads"])


# --- M1: сбой git — код 2, а не «чтений нет» ------------------------------------------------------


def test_scan_missing_base_is_tool_error(repo, capsys):
    repo.write("svc.py", SVC)
    repo.commit("svc")
    code, data = scan_json(repo, capsys, "--base", "no-such-ref")
    assert code == 2
    assert data["scan"] == "scan_error"
    code = m1_check.main(["scan", "--repo", str(repo.path), "--base", "no-such-ref"])
    assert code == 2
    assert "scan_error" in capsys.readouterr().err


def test_verify_missing_base_writes_scan_error_receipt(repo, capsys, tmp_path):
    repo.write("svc.py", SVC)
    head = repo.commit("svc")
    decl = tmp_path / "decl.md"
    decl.write_text("M1: svc.py:12 | x | tests/test_x.py::test_x\n", encoding="utf-8")
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl),
                          "--base", "no-such-ref", "--json"])
    out = capsys.readouterr().out
    assert code == 2
    receipt = json.loads(out)
    assert receipt["scan"] == "scan_error"
    assert receipt["reads"] == []
    written = json.loads(repo.receipt_path(head).read_text(encoding="utf-8"))
    assert written["scan"] == "scan_error"
    assert written["head_sha"] == head
    assert written["base_sha"] is None


def test_scan_diff_failure_is_tool_error(repo, capsys, monkeypatch):
    repo.write("svc.py", SVC)
    repo.commit("svc")
    real_run = subprocess.run

    def failing_diff(args, *rest, **kw):
        if args and args[0] == "git" and "diff" in args:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"diff boom")
        return real_run(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "run", failing_diff)
    code, data = scan_json(repo, capsys)
    assert code == 2
    assert data["scan"] == "scan_error"


def test_verify_diff_failure_writes_scan_error_receipt(repo, capsys, tmp_path, monkeypatch):
    repo.write("svc.py", SVC)
    head = repo.commit("svc")
    decl = tmp_path / "decl.md"
    decl.write_text("M1: svc.py:12 | x | tests/test_x.py::test_x\n", encoding="utf-8")
    real_run = subprocess.run

    def failing_diff(args, *rest, **kw):
        if args and args[0] == "git" and "diff" in args:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"diff boom")
        return real_run(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "run", failing_diff)
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl), "--json"])
    assert code == 2
    written = json.loads(repo.receipt_path(head).read_text(encoding="utf-8"))
    assert written["scan"] == "scan_error"
    assert written["base_sha"] == repo.base  # base получен, сломался именно diff
    assert written["reads"] == []


def test_every_git_call_is_hardened(repo, capsys, monkeypatch):
    repo.write("svc.py", SVC)
    repo.write("run.sh", SCRIPT)
    repo.commit("reads")
    calls = []
    real_run = subprocess.run

    def recording(args, *rest, **kw):
        calls.append(list(args))
        return real_run(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "run", recording)
    code, _ = scan_json(repo, capsys)
    assert code == 0
    git_calls = [c for c in calls if c and c[0] == "git"]
    assert git_calls
    assert all(c[1:4] == ["-c", "core.fsmonitor=false", "--no-replace-objects"] for c in git_calls)
    assert any("--name-status" in c and "-z" in c for c in git_calls)
    assert any(a.startswith(":(literal)") for c in git_calls for a in c)
    assert any("--no-color" in c and "--no-ext-diff" in c and "--no-textconv" in c for c in git_calls)


# --- verify: покрытие, nodeid, квитанция ----------------------------------------------------------


def make_verify_repo(repo) -> str:
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "def test_open_error():\n    assert True\n")
    return repo.commit("svc")


def test_verify_all_covered(repo, capsys, tmp_path):
    head = make_verify_repo(repo)
    decl_text = ("M1: svc.py:5 | при ошибке чтения возвращает None | "
                 "tests/test_svc.py::test_open_error\n"
                 "M1: svc.py:99 | лишняя декларация на строку вне diff | "
                 "tests/test_svc.py::test_open_error\n")
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path)
    assert code == 0
    assert receipt["scan"] == "ok"
    # одна строка декларации покрывает оба чтения строки 5 (json.load и open)
    assert len(receipt["reads"]) == 2
    assert all(r["disposition"] == "tested" and r["test_outcome"] == "declared"
               for r in receipt["reads"])
    assert {r["operation"] for r in receipt["reads"]} == {"json.load", "open"}
    assert receipt["reads"][0]["nodeid"] == "tests/test_svc.py::test_open_error"
    assert receipt["reads"][0]["on_error"] == "при ошибке чтения возвращает None"
    assert repo.receipt_path(head).is_file()
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(tmp_path / "decl.md")])
    assert code == 0
    assert "missing 0" in capsys.readouterr().out


def test_verify_missing_read(repo, capsys, tmp_path):
    make_verify_repo(repo)
    code, receipt, err = verify_json(repo, capsys, "# пустой файл деклараций\n", tmp_path)
    assert code == 1
    assert all(r["disposition"] == "missing" for r in receipt["reads"])
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(tmp_path / "decl.md")])
    assert code == 1
    out = capsys.readouterr().out
    assert "missing" in out
    assert "svc.py:5" in out


def test_verify_not_applicable_counts(repo, capsys, tmp_path):
    make_verify_repo(repo)
    decl_text = "M1: svc.py:5 | not_applicable: чтение в тестовой обёртке с tmp_path\n"
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path)
    assert code == 0
    assert all(r["disposition"] == "not_applicable" for r in receipt["reads"])
    assert all(r["on_error"] == "чтение в тестовой обёртке с tmp_path" for r in receipt["reads"])


def test_verify_nodeid_without_function_is_invalid(repo, capsys, tmp_path):
    make_verify_repo(repo)
    decl_text = "M1: svc.py:5 | err | tests/test_svc.py::test_absent\n"
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path)
    assert code == 1
    assert all(r["test_outcome"] == "invalid_nodeid" for r in receipt["reads"])


def test_verify_nodeid_without_file_is_invalid(repo, capsys, tmp_path):
    make_verify_repo(repo)
    decl_text = "M1: svc.py:5 | err | tests/nope.py::test_open_error\n"
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path)
    assert code == 1
    assert all(r["test_outcome"] == "invalid_nodeid" for r in receipt["reads"])


def test_verify_nodeid_with_semicolon_is_never_executed(repo, capsys, tmp_path, monkeypatch):
    make_verify_repo(repo)
    decl_text = "M1: svc.py:5 | err | tests/test_svc.py::test_open_error;touch pwned\n"
    calls = []
    real_run = subprocess.run

    def recording(args, *rest, **kw):
        calls.append(list(args))
        return real_run(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "run", recording)
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path)
    assert code == 1
    assert all(r["test_outcome"] == "invalid_nodeid" for r in receipt["reads"])
    assert all(c[0] == "git" for c in calls), "hw-m1 не запускает ничего, кроме git"
    assert not (repo.path / "pwned").exists()


def test_verify_unreadable_decl_is_tool_error(repo, capsys, tmp_path):
    make_verify_repo(repo)
    code = m1_check.main(["verify", "--repo", str(repo.path), "--decl",
                          str(tmp_path / "no-such-decl.md")])
    assert code == 2
    assert "decl" in capsys.readouterr().err
    assert not (repo.state / "hw-m1").exists()


@pytest.mark.parametrize("bad_line", [
    "M1: svc.py 5 | поведение | tests/test_svc.py::test_open_error\n",   # нет :<строка>
    "M1: svc.py:5 | только поведение без nodeid\n",                      # нет второго «|»
])
def test_verify_malformed_decl_line_is_tool_error(repo, capsys, tmp_path, bad_line):
    make_verify_repo(repo)
    code, receipt, err = verify_json(repo, capsys, bad_line, tmp_path)
    assert code == 2
    assert "не разобрана" in err or "nodeid" in err


# --- verify --run: живой pytest во временном репо --------------------------------------------------


def test_receipt_schema_atomic_private_dirs(repo, capsys, tmp_path):
    head = make_verify_repo(repo)
    decl = tmp_path / "decl.md"
    decl.write_text("M1: svc.py:5 | при ошибке чтения возвращает None | "
                    "tests/test_svc.py::test_open_error\n", encoding="utf-8")
    previous_umask = os.umask(0o000)  # режим каталогов обязан не зависеть от umask
    try:
        code = m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl), "--json"])
    finally:
        os.umask(previous_umask)
    assert code == 0
    receipt_file = repo.receipt_path(head)
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["schema"] == "m1-v1"
    assert receipt["phase"] == "before_first_review"
    assert receipt["scanner_sha256"] == SCANNER_SHA
    assert receipt["base_sha"] == repo.base
    assert receipt["head_sha"] == head
    assert receipt["scan"] == "ok"
    assert receipt["created_at"]
    assert set(receipt["reads"][0]) == {"file", "line", "operation", "disposition",
                                        "on_error", "nodeid", "test_outcome"}
    # атомарно: рядом с квитанцией не осталось временных файлов
    assert sorted(p.name for p in receipt_file.parent.iterdir()) == [f"{head}.json"]
    for level in (repo.state / "hw-m1", receipt_file.parent):
        assert stat.S_IMODE(level.stat().st_mode) == 0o700
    # печать в --json совпадает с записанным файлом
    printed = json.loads(capsys.readouterr().out)
    assert printed == receipt


def test_verify_worktree_prints_receipt_without_writing(repo, capsys, tmp_path):
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "def test_open_error():\n    assert True\n")
    repo.stage()
    decl_text = "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n"
    code, receipt, err = verify_json(repo, capsys, decl_text, tmp_path, "--worktree")
    assert code == 0
    assert receipt["head_sha"] == "worktree"
    assert receipt["scan"] == "ok"
    assert all(r["disposition"] == "tested" for r in receipt["reads"])
    assert not (repo.state / "hw-m1").exists()


# --- честность квитанции и исхода pytest (правка координатора) ---------------------------------


# --- круг 1 ревью Codex (#1010) -----------------------------------------------------------------


def _decl(tmp_path, text):
    decl = tmp_path / "decl.md"
    decl.write_text(text, encoding="utf-8")
    return decl


def test_repo_subdirectory_scans_from_toplevel(repo, capsys):
    """Находка 1: --repo подкаталог давал «0 чтений» — пути diff от корня."""
    repo.write("pkg/svc.py", "import os\n\ndef f(p):\n    return os.path.lexists(p)\n")
    repo.commit("svc")
    code, top = scan_json(repo, capsys)
    sub = m1_check.main(["scan", "--repo", str(repo.path / "pkg"), "--json"])
    assert sub == 0 and code == 0
    assert json.loads(capsys.readouterr().out)["reads"] == top["reads"] and top["reads"]


@pytest.mark.parametrize("setup", ["bigfile", "attr"])
def test_binary_treated_source_still_scanned(repo, capsys, setup):
    """Находка 2: core.bigFileThreshold и атрибут -diff не прячут добавленные строки."""
    if setup == "bigfile":
        repo.git("config", "core.bigFileThreshold", "1")
    else:
        repo.write(".gitattributes", "*.py -diff\n")
        repo.commit("attrs")
    repo.write("svc.py", "import os\n\ndef f(p):\n    return os.path.lexists(p)\n")
    repo.commit("svc")
    code, data = scan_json(repo, capsys)
    assert code == 0
    assert [r["operation"] for r in data["reads"]] == ["os.path.lexists"]


def test_binary_diff_output_is_tool_error(repo, capsys, monkeypatch):
    repo.write("svc.py", "x = open('a')\n")
    repo.commit("svc")
    real_run = subprocess.run

    def fake(args, *rest, **kw):
        if "--text" in args:
            return subprocess.CompletedProcess(args, 0, b"Binary files a/svc.py and b/svc.py differ\n", b"")
        return real_run(args, *rest, **kw)
    monkeypatch.setattr(subprocess, "run", fake)
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 2
    assert "двоичный diff" in capsys.readouterr().err


@pytest.mark.parametrize("nodeid", [
    "../outside/test_x.py::test_open_error",
    "--junitxml=report.py::test_open_error",
    "tests/test_svc.py::test_open_error[1]",
])
def test_nodeid_outside_or_option_like_is_invalid(repo, capsys, tmp_path, nodeid):
    """Находки 3–4: путь наружу, «опция» pytest и параметр — не идентификатор теста версии."""
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "def test_open_error():\n    assert True\n")
    # файл с именем-«опцией» закоммичен: отсекает только формат nodeid, не отсутствие в коммите
    (repo.path / "--junitxml=report.py").write_text("def test_open_error():\n    pass\n")
    repo.commit("svc")
    code, receipt, _ = verify_json(repo, capsys, f"M1: svc.py:5 | err | {nodeid}\n", tmp_path)
    assert code == 1
    assert {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


def test_untracked_or_uncommitted_test_is_not_declared(repo, capsys, tmp_path):
    """Находка 3: тест должен быть в проверяемом коммите, а не только на диске."""
    make_verify_repo(repo)
    repo.write("tests/test_new.py", "def test_open_error():\n    pass\n")  # не в коммите
    code, receipt, _ = verify_json(repo, capsys,
                                   "M1: svc.py:5 | err | tests/test_new.py::test_open_error\n", tmp_path)
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


def test_symlinked_test_file_is_not_declared(repo, capsys, tmp_path, monkeypatch):
    # цель ссылки — исходник ВНУТРИ репо, сам по себе разбираемый Python с той же функцией:
    # отсекает только проверка режима 120000 (круг 2, п. 9)
    outside = repo.path / "real_test_target.py"
    outside.write_text("def test_open_error():\n    pass\n")
    repo.write("svc.py", SVC_VERIFY)
    os.makedirs(repo.path / "tests", exist_ok=True)
    os.symlink("../real_test_target.py", repo.path / "tests" / "test_link.py")
    repo.commit("svc")
    real_text = m1_check._file_text

    def no_symlink_read(r, head, path, worktree):
        assert path != "tests/test_link.py", "отказ по режиму 120000 до чтения содержимого ссылки"
        return real_text(r, head, path, worktree)
    monkeypatch.setattr(m1_check, "_file_text", no_symlink_read)
    code, receipt, _ = verify_json(repo, capsys,
                                   "M1: svc.py:5 | err | tests/test_link.py::test_open_error\n", tmp_path)
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


@pytest.mark.parametrize("nodeid,ok", [
    ("tests/test_svc.py::TestSvc::test_open_error", True),
    ("tests/test_svc.py::Bogus::test_open_error", False),
    ("tests/test_svc.py::TestSvc::helper", False),
    ("tests/test_svc.py::helper", False),  # не собирается pytest: не доказательство (круг 2, п. 3)
])
def test_nodeid_path_is_resolved_fully(repo, capsys, tmp_path, nodeid, ok):
    """Находка 5: класс::метод проверяется целиком, а не по последнему имени где угодно."""
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "def helper():\n    pass\n\n\nclass TestSvc:\n"
                                    "    def test_open_error(self):\n        assert True\n")
    repo.commit("svc")
    code, receipt, _ = verify_json(repo, capsys, f"M1: svc.py:5 | err | {nodeid}\n", tmp_path)
    assert (code == 0) is ok
    assert {r["test_outcome"] for r in receipt["reads"]} == {"declared" if ok else "invalid_nodeid"}


def test_control_characters_are_escaped_in_output(repo, capsys):
    """Находка 6: ESC и перевод строки в имени файла не управляют терминалом и не дают строк отчёта."""
    name = "evil\x1b[2J\nfake.py"
    repo.write(name, "x = open('a')\n")
    repo.commit("svc")
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "evil\\x1b[2J\\x0afake.py:1" in out
    assert len(out.strip().splitlines()) == 2  # одна находка + итог


def test_not_applicable_needs_a_reason(repo, capsys, tmp_path):
    """Находка 7: исключение без причины — ошибка декларации, не код 0."""
    make_verify_repo(repo)
    assert m1_check.main(["verify", "--repo", str(repo.path),
                          "--decl", str(_decl(tmp_path, "M1: svc.py:5 | not_applicable:   \n"))]) == 2
    assert "без причины" in capsys.readouterr().err


@pytest.mark.parametrize("line", ['if [ ! -f "$file" ]; then', "test ! -d dir || exit 1", "[[ -e x ]] && y"])
def test_shell_negated_tests_are_found(repo, capsys, line):
    """Заметка 8: отрицательные проверки существования тоже чтение состояния."""
    repo.write("run.sh", f"#!/bin/sh\n{line}\n")
    repo.commit("sh")
    code, data = scan_json(repo, capsys)
    assert code == 0 and len(data["reads"]) == 1


def test_python_strings_and_docstrings_are_not_reads(repo, capsys):
    """Заметка 9: документация и строковые метки не считаются чтением; код в той же строке — да."""
    repo.write("svc.py", 'def f(p):\n    """Вызывает open( и os.path.exists."""\n'
                         '    LABEL = ("os.stat", "read_text(")\n'
                         '    msg = f"open( {p}"\n'
                         '    return open(p)  # read_text( в комментарии\n')
    repo.commit("svc")
    code, data = scan_json(repo, capsys)
    assert code == 0
    assert [(r["line"], r["operation"]) for r in data["reads"]] == [(5, "open")]


def test_every_diff_call_carries_safety_flags(repo, capsys, monkeypatch):
    """Заметка 11: защитные флаги у КАЖДОГО вызова diff, а не у одного."""
    repo.write("a.py", "x = open('a')\n")
    repo.write("b.py", "y = open('b')\n")
    repo.commit("two")
    calls, real_run = [], subprocess.run

    def recording(args, *rest, **kw):
        calls.append(list(args))
        return real_run(args, *rest, **kw)
    monkeypatch.setattr(subprocess, "run", recording)
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 0
    diffs = [c for c in calls if "diff" in c]
    assert len(diffs) == 3  # --name-status и по одному на файл
    assert all({"--no-color", "--no-ext-diff", "--no-textconv"} <= set(c) for c in diffs)
    assert all("--text" in c for c in diffs if "--name-status" not in c)


def test_failure_of_second_diff_is_tool_error(repo, capsys, monkeypatch):
    """Заметка 11: отказ построчного diff (не только первого) — код 2."""
    repo.write("svc.py", "x = open('a')\n")
    repo.commit("svc")
    real_run = subprocess.run

    def fake(args, *rest, **kw):
        if "--text" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: boom")
        return real_run(args, *rest, **kw)
    monkeypatch.setattr(subprocess, "run", fake)
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 2


def test_failed_replace_keeps_previous_receipt(repo, capsys, tmp_path, monkeypatch):
    """Заметка 12: атомарность — сбой os.replace не портит прежнюю квитанцию и не оставляет tmp."""
    head = make_verify_repo(repo)
    decl = _decl(tmp_path, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n")
    assert m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl)]) == 0
    before = repo.receipt_path(head).read_bytes()

    def broken(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(m1_check.os, "replace", broken)
    assert m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl)]) == 2
    assert repo.receipt_path(head).read_bytes() == before
    assert sorted(p.name for p in repo.receipt_path(head).parent.iterdir()) == [f"{head}.json"]



# --- круг 2 ревью Codex (#1010) -----------------------------------------------------------------


def test_literal_pathspecs_env_does_not_hide_reads(repo, capsys, monkeypatch):
    """П. 1: GIT_LITERAL_PATHSPECS=1 делал «:(literal)» частью имени → 0 чтений и код 0."""
    repo.write("svc.py", "x = open('a')\n")
    repo.commit("svc")
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    code, data = scan_json(repo, capsys)
    assert code == 0 and [r["operation"] for r in data["reads"]] == ["open"]


def test_bin_kind_comes_from_checked_commit(repo, capsys):
    """П. 2: тип bin/* по проверяемой версии, а не по рабочей копии."""
    repo.write("bin/tool", "#!/bin/sh\ngit rev-list HEAD\n")
    repo.commit("tool")
    (repo.path / "bin" / "tool").write_text("#!/usr/bin/env python3\nprint(1)\n")  # локально подменён
    code, data = scan_json(repo, capsys)
    assert code == 0 and [r["operation"] for r in data["reads"]] == ["git"]


def test_python_bin_without_extension_is_scanned(repo, capsys):
    """П. 7: Python-скрипт в bin/ без расширения."""
    repo.write("bin/tool", "#!/usr/bin/env python3\nimport os\nprint(os.path.lexists('x'))\n")
    repo.commit("tool")
    code, data = scan_json(repo, capsys)
    assert code == 0 and [r["operation"] for r in data["reads"]] == ["os.path.lexists"]


@pytest.mark.parametrize("nodeid", ["svc.py::read_state", "tests/test_svc.py::helper_open_error",
                                    "tests/helpers.py::test_open_error",
                                    "tests/test_svc.py::Helpers::test_open_error"])
def test_non_collected_functions_are_not_tests(repo, capsys, tmp_path, nodeid):
    """П. 3: производственная функция или то, что pytest не соберёт, — не тест."""
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "def helper_open_error():\n    pass\n\n\nclass Helpers:\n"
                                    "    def test_open_error(self):\n        pass\n")
    repo.write("tests/helpers.py", "def test_open_error():\n    pass\n")
    repo.commit("svc")
    code, receipt, _ = verify_json(repo, capsys, f"M1: svc.py:5 | err | {nodeid}\n", tmp_path)
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


def test_added_line_starting_with_plus_plus_keeps_hunk(capsys):
    """П. 4: добавленная строка «++ x» в diff выглядит как «+++ x» и не обрывает hunk."""
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,3 @@\n"
            "++ counter\n+x = 1\n+open(p)\n")
    assert m1_check._parse_added(diff) == [(1, "+ counter"), (2, "x = 1"), (3, "open(p)")]


def test_truncated_hunk_is_tool_error():
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,3 @@\n+x = 1\n"
    with pytest.raises(m1_check.ToolError):
        m1_check._parse_added(diff)


def test_newline_name_and_literal_escape_name_are_distinct_keys(repo, capsys, tmp_path):
    """П. 5: имя с переводом строки и имя с буквальным «\\x0a» — разные ключи деклараций."""
    repo.write("a\nb.py", "x = open('a')\n")
    repo.write("a\\x0ab.py", "y = open('b')\n")
    repo.commit("two")
    decl = "M1: a\\x0ab.py:1 | not_applicable: файл-пример\n"
    code, receipt, _ = verify_json(repo, capsys, decl, tmp_path)
    assert code == 1
    by_file = {r["file"]: r["disposition"] for r in receipt["reads"]}
    assert by_file == {"a\nb.py": "missing", "a\\x0ab.py": "not_applicable"}


def test_nodeid_with_nul_is_invalid_not_traceback(repo, capsys, tmp_path):
    """П. 6: нулевой байт в nodeid — invalid_nodeid, без traceback."""
    make_verify_repo(repo)
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/a\x00.py::test_a\n", tmp_path)
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


def test_state_dir_symlink_is_refused(repo, capsys, tmp_path):
    """П. 8: ссылка вместо каталога квитанций — отказ, права цели не меняются."""
    head = make_verify_repo(repo)
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.chmod(target, 0o755)  # явно: umask раннера (077) не должен влиять на ожидание
    (repo.state).mkdir(parents=True, exist_ok=True)
    os.symlink(target, repo.state / "hw-m1")
    decl = _decl(tmp_path, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n")
    assert m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl)]) == 2
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert not repo.receipt_path(head).exists()


class _Hang(BaseException):
    pass


def _raise_hang(*_):
    raise _Hang("завис на FIFO")


# --- круг 3 Codex по #1010 --------------------------------------------------------------------------


def test_shared_xdg_state_home_keeps_its_mode(repo, capsys, tmp_path):
    """П. 1: общий $XDG_STATE_HOME 0755 не получает chmod 0700, свои каталоги — 0700."""
    make_verify_repo(repo)
    repo.state.mkdir(mode=0o755)
    os.chmod(repo.state, 0o755)
    code, _, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n", tmp_path)
    assert code == 0
    assert stat.S_IMODE(repo.state.stat().st_mode) == 0o755
    assert stat.S_IMODE((repo.state / "hw-m1").stat().st_mode) == 0o700


def test_form_feed_does_not_shift_python_lines(repo, capsys):
    """П. 2: \\f внутри строки — не перевод строки для git и tokenize; чтение на строке 2 видно."""
    repo.write("ff.py", "# comment\f\nopen('a')\n")
    repo.commit("ff")
    code, data = scan_json(repo, capsys)
    assert code == 0
    assert [(r["file"], r["line"]) for r in data["reads"]] == [("ff.py", 2)]


@pytest.mark.parametrize("diff", [
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n",
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n x\n\n",
])
def test_hunk_cut_by_one_line_is_tool_error(diff):
    """П. 3: завершающий перевод строки diff не считается строкой контекста."""
    with pytest.raises(m1_check.ToolError):
        m1_check._parse_added(diff)


def test_receipt_path_is_escaped_in_text_output(repo, capsys, tmp_path, monkeypatch):
    """П. 4: имя репозитория с ESC в пути квитанции печатается экранированным."""
    make_verify_repo(repo)
    monkeypatch.setattr(m1_check, "_repo_name", lambda r: "r\x1b[31mx")
    decl = tmp_path / "decl.md"
    decl.write_text("M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n", encoding="utf-8")
    assert m1_check.main(["verify", "--repo", str(repo.path), "--decl", str(decl)]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "квитанция:" in out


def test_worktree_test_file_swapped_for_fifo_link_does_not_hang(repo, capsys, tmp_path):
    """П. 6: в --worktree файл теста на диске заменён ссылкой на FIFO — отказ без чтения."""
    import signal
    make_verify_repo(repo)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    test_file = repo.path / "tests" / "test_svc.py"
    test_file.unlink()
    os.symlink(fifo, test_file)  # индекс по-прежнему держит обычный файл 100644
    signal.signal(signal.SIGALRM, _raise_hang)  # не OSError: код под проверкой его не проглотит
    signal.alarm(10)
    try:
        code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n",
                                       tmp_path, "--worktree")
    finally:
        signal.alarm(0)
    assert code == 0 and {r["test_outcome"] for r in receipt["reads"]} == {"declared"}  # диск не читается: верен индекс


def test_test_class_with_init_is_not_collected(repo, capsys, tmp_path):
    """П. 7: класс Test* с собственным __init__ pytest не собирает — не доказательство."""
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", "class TestSvc:\n    def __init__(self):\n        pass\n\n"
                                    "    def test_open_error(self):\n        assert True\n")
    repo.commit("svc")
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::TestSvc::test_open_error\n",
                                   tmp_path)
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


@pytest.mark.parametrize("swap", ["file", "dir"])
def test_worktree_test_swapped_for_outside_link_does_not_change_the_answer(repo, capsys, tmp_path, swap):
    """Круг 4: файл или каталог теста в рабочей копии подменён ссылкой на внешний файл с той же
    функцией — проверка типа и пути по открытому fd, ложного declared нет."""
    make_verify_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_svc.py").write_text("def test_open_error():\n    assert True\n", encoding="utf-8")
    tests_dir = repo.path / "tests"
    if swap == "file":
        (tests_dir / "test_svc.py").unlink()
        os.symlink(outside / "test_svc.py", tests_dir / "test_svc.py")
    else:
        (tests_dir / "test_svc.py").unlink()
        tests_dir.rmdir()
        os.symlink(outside, tests_dir)
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n",
                                   tmp_path, "--worktree")
    assert code == 0 and {r["test_outcome"] for r in receipt["reads"]} == {"declared"}  # диск не читается: верен индекс


def test_worktree_regular_test_file_is_still_declared(repo, capsys, tmp_path):
    make_verify_repo(repo)
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n",
                                   tmp_path, "--worktree")
    assert code == 0 and {r["test_outcome"] for r in receipt["reads"]} == {"declared"}


def test_worktree_test_file_replaced_by_fifo_does_not_hang(repo, capsys, tmp_path):
    """FIFO прямо на месте файла теста (не ссылка): открытие без ожидания писателя."""
    import signal
    make_verify_repo(repo)
    test_file = repo.path / "tests" / "test_svc.py"
    test_file.unlink()
    os.mkfifo(test_file)
    signal.signal(signal.SIGALRM, _raise_hang)  # не OSError: код под проверкой его не проглотит
    signal.alarm(10)
    try:
        code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n",
                                       tmp_path, "--worktree")
    finally:
        signal.alarm(0)
    assert code == 0 and {r["test_outcome"] for r in receipt["reads"]} == {"declared"}  # диск не читается: верен индекс


def test_worktree_reads_the_index_blob_not_the_disk(repo, capsys, tmp_path):
    """Круги 4–6: в --worktree текст теста берётся из объекта индекса. Функция есть только на
    диске (не в индексе) — invalid_nodeid; диск подменён чужим, индекс верен — declared."""
    make_verify_repo(repo)
    test_file = repo.path / "tests" / "test_svc.py"
    test_file.write_text("def test_other():\n    assert True\n", encoding="utf-8")
    repo.stage()  # в индексе теперь нет test_open_error
    test_file.write_text("def test_open_error():\n    assert True\n", encoding="utf-8")  # только на диске
    decl = "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n"
    code, receipt, _ = verify_json(repo, capsys, decl, tmp_path, "--worktree")
    assert code == 1 and {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}
    test_file.write_text("def test_open_error():\n    assert True\n", encoding="utf-8")
    repo.stage()
    test_file.unlink()
    os.mkfifo(test_file)  # диск — FIFO; чтения с диска нет, значит и зависания нет
    code, receipt, _ = verify_json(repo, capsys, decl, tmp_path, "--worktree")
    assert code == 0 and {r["test_outcome"] for r in receipt["reads"]} == {"declared"}


def test_unresolved_conflict_is_not_declared(repo, capsys, tmp_path):
    """Круг 7, п. 1: при конфликте ls-files даёт stage 1 (предок) — без stage 0 версии теста нет."""
    make_verify_repo(repo)  # в предке есть test_open_error
    repo.git("checkout", "-q", "-b", "side")
    repo.write("tests/test_svc.py", "def test_side():\n    assert True\n")
    repo.commit("side")
    repo.git("checkout", "-q", "main")
    repo.write("tests/test_svc.py", "def test_main():\n    assert True\n")
    repo.commit("main")
    subprocess.run(["git", "merge", "-q", "side"], cwd=repo.path, capture_output=True)
    stages = repo.git("ls-files", "-s", "--", "tests/test_svc.py")
    assert " 1\t" in stages  # конфликт действительно есть
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n",
                                   tmp_path, "--worktree")
    assert {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


def test_declared_source_encoding_is_respected(repo, capsys, tmp_path):
    """Круг 7, п. 2: unicode_escape превращает «\\x0a» в перевод строки — функция внутри строки."""
    repo.write("svc.py", SVC_VERIFY)
    repo.write("tests/test_svc.py", '# coding: unicode_escape\n# \\x0a"""\ndef test_open_error(): pass\n# """\n')
    repo.commit("svc")
    code, receipt, _ = verify_json(repo, capsys, "M1: svc.py:5 | err | tests/test_svc.py::test_open_error\n", tmp_path)
    assert {r["test_outcome"] for r in receipt["reads"]} == {"invalid_nodeid"}


# --- чтения, которые молча прячут отказ доступа ---------------------------------------------------

HIDING = {
    "glob": ["Path(d).glob('*')", "Path(d).rglob('*')", "glob.glob(d + '/*')", "glob.iglob(d + '/*')",
             "glob(d + '/*')"],
    "os.walk": ["os.walk(d)"],
    "os.access": ["os.access(d, os.R_OK)"],
    "os.path.exists": ["os.path.exists(d)"],
    "os.path.lexists": ["os.path.lexists(d)"],
    "os.path.isfile": ["os.path.isfile(d)"],
    "os.path.isdir": ["os.path.isdir(d)"],
    "os.path.islink": ["os.path.islink(d)"],
}


def test_every_hiding_operation_has_a_form_under_test():
    assert set(HIDING) == m1_check.HIDES_ERROR


@pytest.mark.parametrize("operation,call", [(op, c) for op, calls in HIDING.items() for c in calls])
def test_scan_marks_reads_that_hide_refusal(repo, capsys, operation, call):
    repo.write("svc.py", f"x = {call}\n")
    repo.commit("svc")
    code, data = scan_json(repo, capsys)
    assert code == 0
    assert [r["operation"] for r in data["reads"]] == [operation]
    assert set(data["reads"][0]) == {"file", "line", "operation", "text"}
    assert data["hides_error"] == 1
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 0
    out = capsys.readouterr().out
    assert f"svc.py:1 · {operation} · ПРЯЧЕТ ОТКАЗ · " in out
    assert "внимание: 1 из них молча прячут отказ" in out


@pytest.mark.parametrize("call", ["os.stat(d)", "os.scandir(d)", "os.listdir(d)", "Path(d).iterdir()"])
def test_scan_does_not_mark_reads_that_raise(repo, capsys, call):
    repo.write("svc.py", f"x = {call}\n")
    repo.commit("svc")
    assert scan_json(repo, capsys)[1]["hides_error"] == 0
    assert m1_check.main(["scan", "--repo", str(repo.path)]) == 0
    out = capsys.readouterr().out
    assert "чтений внешнего состояния: 1" in out
    assert "ПРЯЧЕТ" not in out and "внимание" not in out


def test_verify_warns_about_hiding_read_without_changing_the_code(repo, capsys, tmp_path):
    repo.write("svc.py", "x = list(Path(d).glob('*'))\n")
    repo.write("tests/test_svc.py", "def test_missing_dir():\n    assert True\n")
    head = repo.commit("svc")
    decl = tmp_path / "decl.md"
    args = ["verify", "--repo", str(repo.path), "--decl", str(decl)]
    decl.write_text("M1: svc.py:1 | UNKNOWN | tests/test_svc.py::test_missing_dir\n", encoding="utf-8")
    assert m1_check.main(args) == 0
    out = capsys.readouterr().out
    assert "svc.py:1 · glob · ПРЯЧЕТ ОТКАЗ · tested" in out
    assert "внимание: 1 из них" in out
    receipt = json.loads(repo.receipt_path(head).read_text(encoding="utf-8"))
    assert "hides_error" not in receipt
    assert set(receipt["reads"][0]) == {"file", "line", "operation", "disposition",
                                        "on_error", "nodeid", "test_outcome"}
    decl.write_text("M1: svc.py:1 | not_applicable: свой временный каталог\n", encoding="utf-8")
    assert m1_check.main(args) == 0
    out = capsys.readouterr().out
    assert "внимание" not in out and "ПРЯЧЕТ" not in out


@pytest.mark.skipif(os.geteuid() == 0, reason="root читает каталог без прав")
def test_listed_operations_really_hide_refusal(tmp_path):
    """Список HIDES_ERROR сверен с настоящим Python: закрытый родитель, файл внутри есть."""
    import glob
    closed = tmp_path / "closed"
    inner = closed / "inner"
    inner.mkdir(parents=True)
    target = inner / "x"
    target.symlink_to(tmp_path)
    plain = inner / "f"
    plain.write_text("1")
    probes = {
        "glob": lambda: list(inner.glob("*")) + list(inner.rglob("*")) + glob.glob(f"{inner}/*"),
        "os.walk": lambda: list(os.walk(inner)),
        "os.access": lambda: os.access(plain, os.R_OK),
        "os.path.exists": lambda: os.path.exists(plain),
        "os.path.lexists": lambda: os.path.lexists(plain),
        "os.path.isfile": lambda: os.path.isfile(plain),
        "os.path.isdir": lambda: os.path.isdir(inner),
        "os.path.islink": lambda: os.path.islink(target),
    }
    assert set(probes) == m1_check.HIDES_ERROR
    assert all(probe() for probe in probes.values())  # с правами каждая видит содержимое
    closed.chmod(0)
    try:
        assert not any(probe() for probe in probes.values())
        with pytest.raises(PermissionError):
            os.stat(plain)
        with pytest.raises(PermissionError):
            os.scandir(inner)
        with pytest.raises(PermissionError):
            list(inner.iterdir())
    finally:
        closed.chmod(0o700)
