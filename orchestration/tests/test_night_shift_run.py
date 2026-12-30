"""Исполнитель ночной смены: CLI поверх чистого модуля night_shift.

Проверяется поведение снаружи: что оказалось в --out, что отказано и что
дошло до утренней страницы. Git-часть гоняется на настоящем временном
репозитории; исполнитель копии — настоящий (это чтение одного файла),
тяжёлый полный набор — подставной или с подсунутым subprocess.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import night_shift_run  # noqa: E402
import night_verdict as nv  # noqa: E402

MORNING_REPORT = REPO / "tools" / "morning_report.py"
MORNING_NOW = 1795000000.0
SYSTEMD = REPO / "orchestration" / "systemd-user"
SHA = "a" * 40

# Синтетический документ по мотивам Shopware TESTING.md: рецепт лежит в
# списке с отступом, после нужного раздела есть другой с своим блоком —
# берётся первый блок именно нужного раздела.
DOC = """# Тесты

## Hollywool: pytest и pre-commit

Текст раздела.

- Весь набор:

  ```bash
  echo первая строка pytest
  echo вторая строка pytest
  ```

## Другой раздел

  ```bash
  echo из другого раздела
  ```
"""


def _git(workdir, *argv):
    subprocess.run(["git", "-C", str(workdir), *argv], check=True,
                   capture_output=True, text=True)


def _repo(tmp_path, remote=None):
    d = tmp_path / "wt"
    d.mkdir()
    _git(d, "init", "-b", "main")
    _git(d, "config", "user.email", "night@example.com")
    _git(d, "config", "user.name", "night test")
    (d / "README.md").write_text("x", encoding="utf-8")
    _git(d, "add", ".")
    _git(d, "commit", "-m", "init")
    if remote:
        _git(d, "remote", "add", "origin", remote)
    return d


def _patch_full(monkeypatch, result=True):
    """Подставной исполнитель набора: помнит вызовы, закрывается на SHA смены."""
    calls = []

    def factory(workdir, repo, sha, *, mail_live=False):
        def run_full():
            calls.append((repo, sha))
            return {"step": "full", "repo": repo, "sha": sha, "result": result}
        return run_full

    monkeypatch.setattr(night_shift_run, "build_full_executor", factory)
    return calls


def _shift(tmp_path, workdir, ref="main", repo="Vostos007/shopware",
           backup_receipt="нет-квитанции.json", extra=()):
    out = tmp_path / "night.json"
    argv = ["--repo", repo, "--workdir", str(workdir), "--ref", ref,
            "--out", str(out),
            "--backup-receipt", str(tmp_path / backup_receipt), *extra]
    return night_shift_run.main(argv), out


def _write_backup_receipt(tmp_path, name, timestamp):
    p = tmp_path / name
    p.write_text(json.dumps({"timestamp": timestamp}), encoding="utf-8")
    return p


def _steps(data):
    return {r["step"]: r for r in data["steps"]}


# Нет квитанции копии: шаг копии отказан, починки и отката нет, итог записан.


def test_no_backup_receipt_means_no_repair(tmp_path, monkeypatch):
    wt = _repo(tmp_path)
    full = _patch_full(monkeypatch, result=False)
    rc, out = _shift(tmp_path, wt)
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    steps = _steps(data)
    assert steps["backup"]["result"] is not True
    assert "repair" not in steps and "rollback" not in steps
    assert len(full) == 1
    assert any("копия не удалась" in t for t in data["backlog"])


# Квитанция копии: свежая проходит, старая и кривая отказаны; только чтение.


def test_backup_receipt_freshness_and_format(tmp_path):
    now = 1795000000.0

    def check(payload):
        p = tmp_path / "r.json"
        p.write_text(payload, encoding="utf-8")
        return night_shift_run.build_backup_executor(p, "shopware", SHA, now)()

    fresh = check(json.dumps({"timestamp": now - 3600}))
    assert fresh["result"] is True and fresh["step"] == "backup"
    edge = check(json.dumps({"timestamp": now - 23 * 3600}))
    assert edge["result"] is True
    stale = check(json.dumps({"timestamp": now - 25 * 3600}))
    assert stale["result"] is not True and "несвежая" in stale["result"]
    future = check(json.dumps({"timestamp": now + 600}))
    assert future["result"] is not True and "будущ" in future["result"]
    skew = check(json.dumps({"timestamp": now + 60}))
    assert skew["result"] is True  # малый сдвиг часов не бракует копию
    broken = check("не JSON вовсе")
    assert broken["result"] is not True and "непонят" in broken["result"]
    no_field = check(json.dumps({"created": "вчера"}))
    assert no_field["result"] is not True and "timestamp" in no_field["result"]
    # NaN и бесконечность Python разбирает как float: сравнения возраста с
    # ними ложны, без отдельной проверки такая копия прошла бы как свежая.
    for bad in ('{"timestamp": NaN}', '{"timestamp": Infinity}',
                '{"timestamp": -Infinity}'):
        weird = check(bad)
        assert weird["result"] is not True and "timestamp" in weird["result"]


def _offhost_fixture(tmp_path, age=60, **fields):
    folder = tmp_path / "receipts"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "offhost_complete.json"
    epoch = int(MORNING_NOW) - age
    raw = dict(status="offhost_complete", run_id="synthetic", tables=400,
               source_snapshot_id="1234abcd", snapshot_id="f" * 64, dump_sha256="b" * 64,
               snapshot_epoch=epoch, snapshot_utc=datetime.fromtimestamp(
                   epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    path.write_text(json.dumps({**raw, **fields}))
    path.chmod(0o600)
    return path


def _offhost_result(path, repo="shopware"):
    return night_shift_run.build_backup_executor(path, repo, SHA, MORNING_NOW)()["result"]


def test_offhost_service_and_installer_use_existing_shopware_receipt():
    path = "%h/hollywool-state/shopware-db-backup/receipts/offhost_complete.json"
    assert "--backup-receipt " + path + " " in (SYSTEMD / "ci-night-shift.service").read_text()
    assert path in (SYSTEMD / "ci-night-shift-install.sh").read_text()


@pytest.mark.parametrize("age, valid", [(86400, True), (86401, False), (-300, True), (-301, False)])
def test_offhost_freshness_uses_snapshot_time(tmp_path, age, valid):
    path = _offhost_fixture(tmp_path, age, dump_snapshot_id="fedcba98")
    original = path.read_bytes()
    assert (_offhost_result(path) is True) == valid
    assert path.read_bytes() == original


@pytest.mark.parametrize("fields", [
    {"status": "in_progress"}, {"snapshot_epoch": True}, {"snapshot_epoch": 0},
    {"snapshot_epoch": 10**80}, {"snapshot_utc": "2026-01-01T00:00:00Z"},
    {"run_id": " "}, {"source_snapshot_id": "a" * 9}, {"snapshot_id": "zzzzzzzz"},
    {"dump_snapshot_id": None}, {"dump_sha256": "b" * 63}, {"tables": True}, {"tables": 0},
])
def test_offhost_invalid_receipt_never_falls_back_to_timestamp(tmp_path, fields):
    path = _offhost_fixture(tmp_path, timestamp=MORNING_NOW, **fields)
    result = _offhost_result(path)
    assert result is not True and "synthetic" not in result


def test_offhost_rejects_duplicate_fields_and_malformed_data(tmp_path):
    path = _offhost_fixture(tmp_path)
    for payload in (b'{"status":"failed",' + path.read_bytes()[1:], b'\xff', b"[" * 2000, b"{}" * 32769):
        path.write_bytes(payload)
        assert _offhost_result(path) is not True


def test_offhost_rejects_other_repo_before_read(tmp_path, monkeypatch):
    def forbidden(path):
        pytest.fail("another repository must not read the Shopware receipt")

    monkeypatch.setattr(night_shift_run, "_read_offhost", forbidden)
    assert _offhost_result(tmp_path / "offhost_complete.json", "another") is not True


def test_offhost_valid_json_size_boundary(tmp_path):
    path = _offhost_fixture(tmp_path)
    path.write_bytes(path.read_bytes().ljust(65536, b" "))
    assert _offhost_result(path) is True
    path.write_bytes(path.read_bytes() + b" ")
    assert _offhost_result(path) is not True


def test_offhost_no_legacy_or_cross_repo_fallback(tmp_path):
    path = _offhost_fixture(tmp_path)
    assert _offhost_result(path) is True
    assert _offhost_result(path, "another") is not True
    path.write_text(json.dumps({"timestamp": MORNING_NOW}))
    assert _offhost_result(path) is not True


@pytest.mark.parametrize("case", ["file", "dir", "link", "ancestor", "hardlink", "owner"])
def test_offhost_requires_private_regular_file(tmp_path, monkeypatch, case):
    path = _offhost_fixture(tmp_path, timestamp=MORNING_NOW)
    if case == "file":
        path.chmod(0o644)
    elif case == "dir":
        path.parent.chmod(0o755)
    elif case == "link":
        path.symlink_to(path.rename(tmp_path / "other"))
    elif case == "ancestor":
        path.parent.symlink_to(path.parent.rename(tmp_path / "other"))
    elif case == "hardlink":
        os.link(path, tmp_path / "other")
    else:
        monkeypatch.setattr(os, "getuid", lambda: -1)
    assert _offhost_result(path) is not True


# Рефозиторий без описанной точки входа: отказ шага набора с текстом.


def test_repo_without_described_entry_point_refuses_full(tmp_path):
    wt = _repo(tmp_path)
    rc, out = _shift(tmp_path, wt, repo="Vostos007/bitrix")
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    result = _steps(data)["full"]["result"]
    assert result is not True and "точки входа" in result


def test_shopware_checkout_without_recipe_doc_refuses_full(tmp_path):
    wt = _repo(tmp_path)
    rc, out = _shift(tmp_path, wt)  # чекаут без docs/engineering/TESTING.md
    assert rc == 0
    result = _steps(json.loads(out.read_text(encoding="utf-8")))["full"]["result"]
    assert result is not True and "точки входа" in result


# Полный набор: один вызов hw-permit run --kind tests с рецептом из
# документа, дословно, cwd — чекаут; код команды решает зелёность.


def test_full_executor_runs_recipe_under_permit(tmp_path, monkeypatch):
    doc = tmp_path / "wt" / "docs" / "engineering" / "TESTING.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(DOC, encoding="utf-8")
    seen = {}

    def fake_run(argv, cwd=None, env=None, **kw):
        seen["argv"], seen["cwd"], seen["env"] = argv, cwd, env
        prefix = Path(env["PYTHONPYCACHEPREFIX"])
        seen["prefix_fresh"] = prefix.is_dir() and not any(prefix.iterdir())
        seen["prefix"] = prefix
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(night_shift_run.subprocess, "run", fake_run)
    executor = night_shift_run.build_full_executor(
        tmp_path / "wt", "shopware", SHA)
    receipt = executor()
    assert receipt["result"] is True
    # Байткод рецепта — в свежем пустом каталоге вне чекаута, после смены его нет.
    assert seen["prefix_fresh"]
    assert not str(seen["prefix"]).startswith(str(tmp_path / "wt"))
    assert not seen["prefix"].exists()
    assert seen["env"]["PATH"] == os.environ["PATH"]
    assert seen["argv"] == ["hw-permit", "run", "--kind", "tests", "--",
                            "bash", "-c",
                            "echo первая строка pytest\n"
                            "echo вторая строка pytest"]
    assert seen["cwd"] == str(tmp_path / "wt")


def test_full_executor_red_run_is_refused(tmp_path, monkeypatch):
    doc = tmp_path / "wt" / "docs" / "engineering" / "TESTING.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(DOC, encoding="utf-8")

    def fake_run(argv, cwd=None, **kw):
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(night_shift_run.subprocess, "run", fake_run)
    receipt = night_shift_run.build_full_executor(
        tmp_path / "wt", "shopware", SHA)()
    assert receipt["result"] is not True and "красный" in receipt["result"]


def test_extract_recipe_corners(tmp_path):
    doc = tmp_path / "TESTING.md"
    doc.write_text("## Нужный раздел\n\nтекст без блока\n\n"
                   "## Другой\n\n```bash\necho чужой\n```\n",
                   encoding="utf-8")
    assert night_shift_run.extract_bash_recipe(doc, "## Нужный раздел") is None
    assert night_shift_run.extract_bash_recipe(
        tmp_path / "нет-файла.md", "## Нужный раздел") is None
    unclosed = tmp_path / "u.md"
    unclosed.write_text("## S\n\n```bash\necho без конца\n",
                        encoding="utf-8")
    assert night_shift_run.extract_bash_recipe(unclosed, "## S") is None


# Честность SHA: ref разрешается git-ом, чекаут обязан стоять на нём,
# origin обязан совпадать с --repo; иначе отказ до запуска исполнителей.


def test_resolve_ref_and_head(tmp_path):
    wt = _repo(tmp_path)
    sha = night_shift_run.resolve_ref(wt, "HEAD")
    assert len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
    assert night_shift_run.head_sha(wt) == sha
    assert night_shift_run.resolve_ref(wt, "нет-такого-рефа") is None


def test_ref_reaches_result_and_branch_night(tmp_path, monkeypatch):
    wt = _repo(tmp_path)
    _git(wt, "branch", "night-broken")
    (wt / "README.md").write_text("y", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "second")
    _git(wt, "checkout", "-q", "night-broken")
    _patch_full(monkeypatch, result=True)
    rc, out = _shift(tmp_path, wt, ref="night-broken")
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["ref"] == "night-broken"
    assert data["sha"] == night_shift_run.resolve_ref(wt, "night-broken")


def test_out_records_started_at_utc_before_shift(tmp_path, monkeypatch):
    """Итог дописывает started_at — ISO UTC момента начала смены, взятого
    до run_shift: метка не позже работы исполнителя набора."""
    wt = _repo(tmp_path)
    full_at = {}

    def factory(workdir, repo, sha, *, mail_live=False):
        def run_full():
            full_at["at"] = time.time()
            return {"step": "full", "repo": repo, "sha": sha, "result": True}
        return run_full

    monkeypatch.setattr(night_shift_run, "build_full_executor", factory)
    rc, out = _shift(tmp_path, wt)
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    started = datetime.fromisoformat(data["started_at"])
    assert started.utcoffset() == timedelta(0)
    assert started.timestamp() <= full_at["at"]


def test_written_shift_file_feeds_night_verdict(tmp_path, monkeypatch):
    """Файл смены с started_at читается утренней строкой ровно так: ночь
    берётся по started_at, зелёный шаг full с repo/sha смены — ок."""
    wt = _repo(tmp_path)
    _patch_full(monkeypatch, result=True)
    rc, out = _shift(tmp_path, wt)
    assert rc == 0
    home = tmp_path / "home"
    (home / ".local" / "state" / "hw-morning").mkdir(parents=True)
    shutil.copy(out, home / ".local" / "state" / "hw-morning" / "night.json")
    monkeypatch.setattr(nv, "_home", lambda: home)
    now = datetime.now(timezone.utc)
    comp = nv._ci_night_shift_component(now - timedelta(hours=1),
                                        now + timedelta(hours=1),
                                        nv.BudgetRunner())
    assert comp["status"] == nv.STATUS_OK


def test_checkout_not_on_ref_refused(tmp_path, monkeypatch, capsys):
    wt = _repo(tmp_path)
    _git(wt, "branch", "night-broken")
    (wt / "README.md").write_text("y", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "second")  # main ушёл вперёд ветки
    full = _patch_full(monkeypatch, result=True)
    rc, out = _shift(tmp_path, wt, ref="night-broken")
    assert rc == 2
    assert "чекаут" in capsys.readouterr().err
    assert not out.exists()
    assert full == []  # исполнители не звались вовсе


@pytest.mark.parametrize("kind", ["tracked", "staged", "untracked",
                                  "assume-unchanged", "skip-worktree"])
def test_dirty_checkout_refused(tmp_path, monkeypatch, capsys, kind):
    # Квитанция называет SHA коммита; правка в дереве (рецепт, тест или
    # посторонний файл) выполнилась бы под этим SHA. Такой чекаут — отказ
    # до любого исполнителя.
    wt = _repo(tmp_path, remote="https://github.com/Vostos007/shopware.git")
    if kind == "untracked":
        (wt / "extra_test.py").write_text("x", encoding="utf-8")
    elif kind in ("assume-unchanged", "skip-worktree"):
        # Флаг индекса прячет правку от git status: правка исполнилась бы.
        _git(wt, "update-index", f"--{kind}", "README.md")
        (wt / "README.md").write_text("changed", encoding="utf-8")
    else:
        (wt / "README.md").write_text("changed", encoding="utf-8")
        if kind == "staged":
            _git(wt, "add", "README.md")
    full = _patch_full(monkeypatch, result=True)
    receipt = _write_backup_receipt(tmp_path, "receipt.json", time.time() - 60)
    rc, out = _shift(tmp_path, wt, backup_receipt=receipt.name)
    assert rc == 2
    assert "изменения" in capsys.readouterr().err
    assert not out.exists()
    assert full == []


def _ignore(wt, *patterns):
    (wt / ".gitignore").write_text("\n".join(patterns) + "\n",
                                   encoding="utf-8")
    _git(wt, "add", ".gitignore")
    _git(wt, "commit", "-m", "ignore")


def test_ignored_code_refused(tmp_path, monkeypatch, capsys):
    # Игнорируемый файл тоже может быть кодом, который соберёт pytest
    # (в shopware так игнорируется tests/test_local_secrets.py).
    wt = _repo(tmp_path, remote="https://github.com/Vostos007/shopware.git")
    _ignore(wt, "*secrets*")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_local_secrets.py").write_text("x", encoding="utf-8")
    full = _patch_full(monkeypatch, result=True)
    receipt = _write_backup_receipt(tmp_path, "receipt.json", time.time() - 60)
    rc, out = _shift(tmp_path, wt, backup_receipt=receipt.name)
    assert rc == 2
    assert "test_local_secrets" in capsys.readouterr().err
    assert not out.exists()
    assert full == []


def test_ignored_env_and_caches_allowed(tmp_path, monkeypatch):
    # Окружение рецепта (.venv) и кэши — не код смены: смена идёт.
    wt = _repo(tmp_path, remote="https://github.com/Vostos007/shopware.git")
    _ignore(wt, ".venv/", "__pycache__/", ".pytest_cache/")
    (wt / ".venv" / "bin").mkdir(parents=True)
    (wt / ".venv" / "bin" / "python3").write_text("x", encoding="utf-8")
    (wt / "pkg" / "__pycache__").mkdir(parents=True)
    (wt / "pkg" / "__pycache__" / "m.pyc").write_text("x", encoding="utf-8")
    (wt / ".pytest_cache").mkdir()
    (wt / ".pytest_cache" / "v").write_text("x", encoding="utf-8")
    _patch_full(monkeypatch, result=True)
    receipt = _write_backup_receipt(tmp_path, "receipt.json", time.time() - 60)
    rc, out = _shift(tmp_path, wt, backup_receipt=receipt.name)
    assert rc == 0, out


def test_origin_mismatch_refused(tmp_path, capsys):
    wt = _repo(tmp_path, remote="git@github.com:Other/repo.git")
    rc, out = _shift(tmp_path, wt)
    assert rc == 2
    assert "origin" in capsys.readouterr().err
    assert not out.exists()


def test_origin_match_allows_shift(tmp_path, monkeypatch):
    wt = _repo(tmp_path, remote="https://github.com/Vostos007/shopware.git")
    _patch_full(monkeypatch, result=True)
    receipt = _write_backup_receipt(tmp_path, "receipt.json", time.time() - 60)
    rc, out = _shift(tmp_path, wt, backup_receipt=receipt.name)
    assert rc == 0
    assert _steps(json.loads(out.read_text(encoding="utf-8")))["full"][
        "result"] is True


# --apply не реализован: отказ с понятным текстом, итог не пишется.


def test_apply_refused(tmp_path, capsys):
    wt = _repo(tmp_path)
    rc, out = _shift(tmp_path, wt, extra=["--apply"])
    assert rc == 2
    assert "не реализован" in capsys.readouterr().err
    assert not out.exists()


# Зелёная ночь: файл --out читается утренним отчётом, сигнал не встаёт.


def test_green_shift_file_feeds_morning_report(tmp_path, monkeypatch):
    wt = _repo(tmp_path)
    _patch_full(monkeypatch, result=True)
    receipt = _write_backup_receipt(tmp_path, "receipt.json", time.time() - 60)
    rc, out = _shift(tmp_path, wt, backup_receipt=receipt.name)
    assert rc == 0
    morning = tmp_path / "morning"
    env = os.environ.copy()
    env["XDG_STATE_HOME"] = str(tmp_path / "xdg")
    env.pop("HW_BOARD_DB", None)
    r = subprocess.run(
        [sys.executable, str(MORNING_REPORT), "--night", str(out),
         "--out", str(morning), "--now", str(MORNING_NOW)],
        env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    text = (morning / "night.md").read_text(encoding="utf-8")
    assert "зелёный" in text
    assert not (morning / "ALERT").exists()


# Юниты и таймер: файлы по спецификации, скрипт установки systemctl не зовёт.


def test_units_and_install_script():
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    timer = (SYSTEMD / "ci-night-shift.timer").read_text(encoding="utf-8")
    assert "OnFailure=hollywool-hw-work-failure@%N.service" in service
    assert "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin" \
        in service
    assert "Nice=10" in service
    assert "night_shift_run.py" in service
    exec_start = next(l for l in service.splitlines()
                       if l.startswith("ExecStart="))
    assert "--apply" not in exec_start  # только наблюдение
    # Своя копия Shopware для ночи, не общий чекаут сессий; перед сменой
    # она встаёт на свежий origin/main, и проверяется именно он.
    assert "--workdir %h/Dev/shopware-night" in exec_start
    assert "--ref origin/main" in exec_start
    # Код ночной смены -- из своей копии репозитория, не из общего
    # чекаута сессий: скрипт и модули одной ночи из одной копии.
    assert "%h/Dev/hollywool-agents-night/orchestration/night_shift_run.py" \
        in exec_start
    working_dir = next(l for l in service.splitlines()
                       if l.startswith("WorkingDirectory="))
    assert "WorkingDirectory=%h/Dev/hollywool-agents-night" in service
    assert "%h/Dev/hollywool-agents/" not in exec_start  # общий чекаут
    assert "%h/Dev/hollywool-agents/" not in working_dir
    pre = [l for l in service.splitlines() if l.startswith("ExecStartPre=")]
    # Копия кода ночи встаёт на свежий origin/main до проверки Shopware.
    hwa_pre = [i for i, l in enumerate(pre) if "hollywool-agents-night" in l]
    first_shopware = next(i for i, l in enumerate(pre)
                          if "shopware-night" in l)
    assert any("fetch" in pre[i] for i in hwa_pre)
    assert any("checkout --quiet --detach origin/main" in pre[i]
               for i in hwa_pre)
    assert all(i < first_shopware for i in hwa_pre)
    assert any("fetch" in l and "shopware-night" in l for l in pre)
    assert any("checkout --quiet --detach origin/main" in l for l in pre)
    assert "Dropshipping" not in exec_start
    assert "23:30:00 Europe/Paris" in timer
    assert "ci-night-shift.service" in timer
    install = (SYSTEMD / "ci-night-shift-install.sh").read_text(encoding="utf-8")
    for line in install.splitlines():
        if "systemctl" in line:
            assert line.lstrip().startswith("#") or line.lstrip().startswith(
                "echo"), line



def _clean_checks(service):
    """Строки ExecStartPre с проверкой чистоты: {копия: (индекс, команда)}."""
    pre = [l for l in service.splitlines() if l.startswith("ExecStartPre=")]
    found = {}
    for i, line in enumerate(pre):
        if "status --porcelain --untracked-files=all" in line:
            for repo in ("hollywool-agents-night", "shopware-night"):
                if "%h/Dev/" + repo + " " in line:
                    found[repo] = (i, line)
    return pre, found


def test_night_copies_must_be_clean_before_start():
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    pre, found = _clean_checks(service)
    assert set(found) == {"hollywool-agents-night", "shopware-night"}
    for repo, (idx, _line) in found.items():
        checkout = next(i for i, l in enumerate(pre)
                        if "%h/Dev/" + repo + " checkout" in l)
        # checkout сохраняет совместимые правки: проверка идёт после него.
        assert idx > checkout, repo
        # Копия только ночи: перед проверкой она приводится к SHA, иначе
        # след прошлого прогона (его артефакты) отказывает следующую ночь.
        clean = next(i for i, l in enumerate(pre)
                     if "%h/Dev/" + repo + " clean" in l)
        assert checkout < clean < idx, repo
        assert " -ffdx" in pre[clean], repo


def test_clean_step_leaves_recipe_env_in_shopware_copy():
    """Рецепт набора зовёт python3 из $PWD/.venv: clean копии Shopware его не
    сносит. Копия кода ночи держит только git-файлы, там исключений нет."""
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    clean = {}
    for line in service.splitlines():
        if line.startswith("ExecStartPre=") and " clean" in line:
            for repo in ("hollywool-agents-night", "shopware-night"):
                if "%h/Dev/" + repo + " clean" in line:
                    clean[repo] = line
    assert set(clean) == {"hollywool-agents-night", "shopware-night"}
    assert "-e .venv" in clean["shopware-night"]
    assert "-e " not in clean["hollywool-agents-night"]


def test_git_clean_removes_ignored_leftovers_but_keeps_venv(tmp_path):
    """Сам вызов clean из юнита снимает игнорируемый след прогона; в копии
    Shopware окружение рецепта (.venv) остаётся."""
    import subprocess
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    for repo, keep_venv in (("hollywool-agents-night", False),
                            ("shopware-night", True)):
        work = tmp_path / "Dev" / repo  # как %h/Dev/<копия> в юните
        work.mkdir(parents=True)
        git = ["git", "-C", str(work)]
        subprocess.run(git + ["init", "-q"], check=True)
        (work / ".gitignore").write_text(".venv/\n.agent/\n.pytest_cache/\n",
                                        encoding="utf-8")
        (work / "tracked.txt").write_text("x", encoding="utf-8")
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["-c", "user.name=t", "-c", "user.email=t@t",
                              "commit", "-qm", "init"], check=True)
        for rel in (".venv/bin/python3", ".agent/artifacts/task_x/render_cache/f",
                    ".pytest_cache/v/f"):
            p = work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x", encoding="utf-8")
        line = next(l for l in service.splitlines()
                    if l.startswith("ExecStartPre=")
                    and "%h/Dev/" + repo + " clean" in l)
        cmd = line[len("ExecStartPre="):].replace("%h", str(tmp_path))
        subprocess.run(cmd, shell=True, check=True)
        assert not (work / ".agent").exists(), repo
        assert not (work / ".pytest_cache").exists(), repo
        assert (work / "tracked.txt").read_text(encoding="utf-8") == "x"
        assert (work / ".venv").exists() is keep_venv, repo
        left = subprocess.run(git + ["status", "--porcelain",
                                     "--ignored=matching",
                                     "--untracked-files=all"],
                              capture_output=True, text=True).stdout.strip()
        assert left in (("", "!! .venv/") if keep_venv else ("",)), (repo, left)


def test_strict_check_refuses_ignored_file_after_clean(tmp_path):
    """clean живёт только в юните: night_shift_run.py по-прежнему отказывает
    на игнорируемом файле, появившемся уже после clean."""
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["init", "-q"], check=True)
    (repo / ".gitignore").write_text(".agent/\n", encoding="utf-8")
    subprocess.run(git + ["add", ".gitignore"], check=True)
    subprocess.run(git + ["-c", "user.name=t", "-c", "user.email=t@t",
                          "commit", "-qm", "init"], check=True)
    assert night_shift_run.worktree_changes(repo) == []
    subprocess.run(git + ["clean", "-ffdx"], check=True)
    assert night_shift_run.worktree_changes(repo) == []
    trace = repo / ".agent" / "artifacts" / "task_000000000001" / "render_cache"
    trace.mkdir(parents=True)
    changes = night_shift_run.worktree_changes(repo)
    # git сворачивает совпавшее правило каталога в одну строку
    assert changes == ["!! .agent/"], changes


def test_clean_check_refuses_dirty_copy(tmp_path):
    import subprocess
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    _pre, found = _clean_checks(service)
    _idx, line = found["hollywool-agents-night"]
    repo = tmp_path / "Dev" / "hollywool-agents-night"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["init", "-q"], check=True)
    (repo / "a.txt").write_text("1\n", encoding="utf-8")
    subprocess.run(git + ["add", "a.txt"], check=True)
    subprocess.run(git + ["-c", "user.name=t", "-c", "user.email=t@t",
                          "commit", "-qm", "init"], check=True)
    # systemd: %h -> домашний каталог, $$ -> $.
    cmd = line[len("ExecStartPre="):].replace("%h", str(tmp_path)) \
        .replace("$$", "$")
    argv = ["/bin/sh", "-c", cmd.split("-c ", 1)[1].strip()[1:-1]]

    def rc():
        return subprocess.run(argv, capture_output=True).returncode

    assert rc() == 0  # чистая копия проходит
    # Сбой git status (rc 128) -- отказ, а не пустой вывод и проход.
    subprocess.run(git + ["config", "status.showStash", "invalid"],
                   check=True)
    assert subprocess.run(git + ["status", "--porcelain"],
                          capture_output=True).returncode != 0
    assert rc() != 0
    subprocess.run(git + ["config", "--unset", "status.showStash"],
                   check=True)
    assert rc() == 0
    (repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
    assert rc() != 0  # лишний файл
    (repo / "extra.py").unlink()
    (repo / "a.txt").write_text("2\n", encoding="utf-8")
    assert rc() != 0  # правка в отслеживаемом файле
    subprocess.run(git + ["add", "a.txt"], check=True)
    assert rc() != 0  # правка в индексе
    subprocess.run(git + ["reset", "-q", "--hard"], check=True)
    assert rc() == 0
    # Правка под флагом индекса не видна git status, но копия грязная.
    for flag in ("--assume-unchanged", "--skip-worktree"):
        subprocess.run(git + ["update-index", flag, "a.txt"], check=True)
        (repo / "a.txt").write_text("3\n", encoding="utf-8")
        assert subprocess.run(git + ["status", "--porcelain"],
                              capture_output=True, text=True).stdout == ""
        assert rc() != 0, flag
        subprocess.run(git + ["update-index", "--no" + flag[1:], "a.txt"],
                       check=True)
        subprocess.run(git + ["checkout", "-q", "--", "a.txt"], check=True)
        assert rc() == 0, flag


def test_stale_bytecode_ignored_with_fresh_prefix(tmp_path):
    """Старый .pyc того же размера и mtime исполняется, пока нет свежего
    PYTHONPYCACHEPREFIX; со свежим префиксом исполняется исходник SHA."""
    import py_compile
    src = tmp_path / "m.py"
    src.write_text("X = 2\n", encoding="utf-8")
    os.utime(src, (1_700_000_000, 1_700_000_000))
    py_compile.compile(str(src), doraise=True)
    src.write_text("X = 1\n", encoding="utf-8")
    os.utime(src, (1_700_000_000, 1_700_000_000))
    cmd = [sys.executable, "-c", "import m; print(m.X)"]
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")}
    stale = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True,
                           text=True)
    assert stale.stdout.strip() == "2"
    fresh = tmp_path / "prefix"
    fresh.mkdir()
    ok = subprocess.run(cmd, cwd=tmp_path,
                        env=dict(env, PYTHONPYCACHEPREFIX=str(fresh)),
                        capture_output=True, text=True)
    assert ok.stdout.strip() == "1"


def test_missing_recipe_env_fails_before_the_run(tmp_path):
    """Без .venv в копии Shopware юнит отказывает до night_shift_run, с причиной;
    с исполняемым .venv/bin/python3 проверка проходит. Шаг стоит после clean."""
    service = (SYSTEMD / "ci-night-shift.service").read_text(encoding="utf-8")
    lines = [ln for ln in service.splitlines() if ln.startswith(("ExecStartPre=", "ExecStart="))]
    # Шаг проверки .venv — единственный test -x; установка браузера тоже зовёт python3 из .venv.
    venv = [i for i, ln in enumerate(lines) if "test -x %h/Dev/shopware-night/.venv/bin/python3" in ln]
    clean = [i for i, ln in enumerate(lines) if "shopware-night clean" in ln]
    start = [i for i, ln in enumerate(lines) if ln.startswith("ExecStart=")]
    assert len(venv) == 1 and clean and start
    assert clean[0] < venv[0] < start[0]
    cmd = lines[venv[0]].split("=", 1)[1]
    assert cmd.startswith("/bin/sh -c '") and cmd.endswith("'")
    script = cmd[len("/bin/sh -c '"):-1].replace("%h", str(tmp_path))
    copy = tmp_path / "Dev" / "shopware-night"
    copy.mkdir(parents=True)
    r = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
    assert r.returncode != 0 and "ОТКАЗ" in r.stderr
    py = copy / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    r = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_shopware_night_install_uses_private_refs():
    text = (SYSTEMD / "ci-night-shift-install.sh").read_text()
    assert "git clone --single-branch --no-tags --branch main --no-checkout https://github.com/Vostos007/shopware.git ~/Dev/shopware-night" in text
    assert "git -C ~/Dev/shopware-night checkout --detach origin/main" in text
    assert "git worktree add --detach <эта копия> origin/main" not in text.split("cd ~/Dev/shopware-night")[0]


def test_install_script_bootstraps_venv_inside_the_night_copy():
    """Шаг создания окружения печатается с переходом в копию и абсолютными путями:
    после git clone текущий каталог остаётся исходным чекаутом."""
    text = (SYSTEMD / "ci-night-shift-install.sh").read_text(encoding="utf-8")
    assert "cd ~/Dev/shopware-night\"" in text
    assert "-m venv ~/Dev/shopware-night/.venv\"" in text
    assert "~/Dev/shopware-night/.venv/bin/python3 -m pip install -e '.[dev]'" in text
    assert "pip install '.[dev]'" not in text


def test_unit_installs_playwright_browser_after_venv_check_before_start():
    """Браузер ставится из .venv копии после проверки .venv и до набора:
    27.11 ночь упала на 169 UI-тестах без сборки chromium под новую версию."""
    text = (REPO / "orchestration" / "systemd-user" / "ci-night-shift.service").read_text(encoding="utf-8")
    lines = text.splitlines()
    browser = [i for i, s in enumerate(lines)
               if s == "ExecStartPre=%h/Dev/shopware-night/.venv/bin/python3 -m playwright install chromium"]
    venv = [i for i, s in enumerate(lines) if s.startswith("ExecStartPre=") and "test -x %h/Dev/shopware-night/.venv" in s]
    clean_check = [i for i, s in enumerate(lines) if s.startswith("ExecStartPre=")
                   and "git -C %h/Dev/shopware-night status --porcelain" in s]
    start = [i for i, s in enumerate(lines) if s.startswith("ExecStart=")]
    assert len(browser) == 1 and len(venv) == 1 and len(clean_check) == 1 and len(start) == 1
    # Кэш не трогается, пока копия не признана чистой; сбой загрузки — после проверки.
    assert venv[0] < clean_check[0] < browser[0] < start[0]
    pre = [s for s in lines if s.startswith("ExecStartPre=")]
    assert pre[-1] == lines[browser[0]]


def test_unit_uses_its_own_playwright_cache():
    """install чистит в кэше сборки других версий: у ночи свой кэш, не общий."""
    text = (REPO / "orchestration" / "systemd-user" / "ci-night-shift.service").read_text(encoding="utf-8")
    assert "\nEnvironment=PLAYWRIGHT_BROWSERS_PATH=%h/.cache/ms-playwright-night\n" in text
    assert text.count("PLAYWRIGHT_BROWSERS_PATH=") == 1


def test_unit_measures_only_its_own_cgroup():
    """Смена вне orca-worker не должна ждать запас памяти группы агентов."""
    text = (REPO / "orchestration" / "systemd-user" / "ci-night-shift.service").read_text(encoding="utf-8")
    assert "\nEnvironment=HW_PERMIT_OWN_CGROUP=1\n" in text
    assert "HW_PERMIT_PRIORITY" not in text


def test_release_probes_use_the_same_environment_as_the_browser_installer():
    unit = REPO / "orchestration/systemd-user/ci-night-shift.service"
    lines = unit.read_text(encoding="utf-8").splitlines()
    env, = [line.removeprefix("Environment=HW_VENV=") for line in lines
            if line.startswith("Environment=HW_VENV=")]
    assert env == "%h/Dev/shopware-night/.venv"
    assert f"ExecStartPre={env}/bin/python3 -m playwright install chromium" in lines


@pytest.mark.parametrize("full_ok,expected", [(True, 0), (False, 1)])
def test_service_exit_reflects_full_suite_after_receipt(tmp_path, monkeypatch, full_ok, expected):
    wt = _repo(tmp_path)
    calls = _patch_full(monkeypatch, result=full_ok)
    rc, out = _shift(tmp_path, wt, extra=("--fail-on-red",))
    data = json.loads(out.read_text())
    assert rc == expected and len(calls) == 1
    assert data["observe"] is True
    assert set(_steps(data)) == {"backup", "full"}
    assert (_steps(data)["full"]["result"] is True) == full_ok
    unit = (SYSTEMD / "ci-night-shift.service").read_text()
    command, = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    assert "--fail-on-red" in command.split() and "--apply" not in command.split()


def test_shift_prepares_pinned_shopware_comparisons_and_missing_babel():
    service = (SYSTEMD / "ci-night-shift.service").read_text()
    pre, checks = _clean_checks(service)
    history, = [line for line in pre if "--no-write-fetch-head" in line]
    assert history.endswith(
        "--no-tags origin b67231cbe27a43b95e308e1b353109106fd99c2e "
        "f6e8213f041622add9ec61f7dafe108302de4fc9")
    assert "-C %h/Dev/shopware-night fetch" in history
    bootstrap, = [line for line in pre if "babel==" in line]
    assert pre.index(bootstrap) > checks["shopware-night"][0]
    assert "--python %h/Dev/shopware-night/.venv/bin/python3" in bootstrap
    assert "--no-deps --only-binary=:all: --require-hashes" in bootstrap
    assert "babel==2.18.0 --hash=sha256:e2b422b277c2b9a9630c1d7903c2a00d0830c409c59ac8cae9081c92f1aeba35" in bootstrap


@pytest.mark.parametrize("case", ["trusted", "attached", "origin", "runner", "ci", "path", "stale", "dirty", "host"])
def test_mail_live_only_for_private_detached_main(tmp_path, monkeypatch, case):
    wt = _repo(tmp_path, "https://github.com/Vostos007/shopware.git")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    if case != "attached":
        _git(wt, "checkout", "--detach")
    if case == "origin":
        _git(wt, "remote", "set-url", "origin", "https://example.org/Vostos007/shopware.git")
    if case == "stale":
        _git(wt, "commit", "--allow-empty", "-m", "other")
    if case == "dirty":
        (wt / "README.md").write_text("dirty")
    monkeypatch.setattr(night_shift_run, "MAIL_WORKDIR", tmp_path if case == "path" else wt)
    monkeypatch.setattr(night_shift_run.socket, "gethostname", lambda: "other" if case == "host" else "hw-work")
    for key in list(os.environ):
        if key in ("CI", "GITHUB_ACTIONS") or key.startswith("RUNNER_"):
            monkeypatch.delenv(key)
    if case == "runner":
        monkeypatch.setenv("RUNNER_NAME", "test")
    if case == "ci":
        monkeypatch.setenv("CI", "1")
    assert night_shift_run._mail_source_allowed(wt, night_shift_run.head_sha(wt)) == (case == "trusted")


@pytest.mark.parametrize("enabled", [True, False])
def test_mail_live_passes_only_config_pointer(tmp_path, monkeypatch, enabled):
    doc = tmp_path / "docs" / "engineering" / "TESTING.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(DOC)
    seen = {}
    for key in ("HW_MAIL_LIVE_CONFIG", "HW_MAIL_LIVE_SHA256", "HW_MAIL_LIVE_DIR"):
        monkeypatch.setenv(key, "stale")

    def capture(argv, cwd, env):
        seen.update(env)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(subprocess, "run", capture)
    monkeypatch.setattr(night_shift_run, "_mail_source_allowed", lambda *_: True)
    run = night_shift_run.build_full_executor(tmp_path, "shopware", "a" * 40, mail_live=enabled)
    assert run()["result"] is True
    assert "HW_MAIL_LIVE_DIR" not in seen and "HW_MAIL_LIVE_SHA256" not in seen
    config = str(Path.home() / ".config/hw-run/shopware-mail-live/night.env")
    assert seen.get("HW_MAIL_LIVE_CONFIG") == (config if enabled else None)
    assert "--mail-live" in (SYSTEMD / "ci-night-shift.service").read_text()


def test_untrusted_mail_context_never_runs_recipe(tmp_path, monkeypatch):
    doc = tmp_path / "docs" / "engineering" / "TESTING.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(DOC)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("untrusted suite"))
    run = night_shift_run.build_full_executor(tmp_path, "shopware", "a" * 40, mail_live=True)
    assert run()["result"] == "Unverified local mail fixture context"
