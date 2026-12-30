#!/usr/bin/env python3
"""Исполнитель ночной смены: CLI поверх чистого модуля night_shift.

Один прогон одной ночи для одного репозитория: разрешает ref в полный SHA,
проверяет, что чекаут стоит именно на нём без изменений поверх (правки,
индекс, неотслеживаемые и игнорируемые файлы, кроме окружения .venv и
кэшей; флаги индекса assume-unchanged и skip-worktree — тоже отказ;
рецепт идёт со свежим PYTHONPYCACHEPREFIX, старый байткод не читается) и что origin совпадает с --repo
(квитанция обязана говорить правду о том, что проверялось), собирает
исполнителей шагов и пишет итог run_shift в --out атомарно (tmp + rename),
утренним отчётом читается через --night. Итог дополняется полем ref.

По умолчанию режим наблюдения: починка, откат и запись в бэклог не
исполняются. Флаг --apply пока не реализован и отказывает с текстом:
включение записи — отдельное решение владельца.

Read only the existing Shopware offhost completion receipt. Its dump timestamp
must be within 24 hours with at most five minutes of clock skew. Explicit legacy
receipt paths still use timestamp. Never read a dump or contact the database.

Исполнитель полного набора вызывает ОДНУ существующую точку входа
репозитория и не inventирует своих строк pytest. Для shopware это рецепт
из docs/engineering/TESTING.md чекаута, раздел «Hollywool: pytest и
pre-commit», первый bash-блок дословно, целиком под
hw-permit run --kind tests -- bash -c; для репозитория без описанной точки
входа — отказ шага с текстом.

Всю механику network/файлов держит этот модуль; night_shift остаётся
чистым. Юниты и таймер systemd лежат рядом в systemd-user и ставятся
отдельным скриптом; сам исполнитель их не ставит и не включает.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path

from ci_debt import _repo_ok
from night_shift import (STEP_BACKUP, STEP_FULL, STEP_REPAIR, STEP_ROLLBACK,
                         STEP_RECORD, run_shift)

BACKUP_MAX_AGE_S = 24 * 3600
BACKUP_CLOCK_SKEW_S = 300
# Рецепты полного набора: короткое имя репозитория → где описана точка
# входа. Репозитория здесь нет — исполнитель набора откажет шагом.
RECIPE_DOC = "docs/engineering/TESTING.md"
RECIPE_SECTION = "## Hollywool: pytest и pre-commit"
RECIPE_REPOS = ("shopware",)
PERMIT = "hw-permit"
# Класс правки решает отдельный механизм (ci_decision над изменёнными
# файлами); пока исполнитель работает наблюдением, класс обычный.
_RISKY = False


def _receipt(step, repo, sha, result):
    return {"step": step, "repo": repo, "sha": sha, "result": result}


def resolve_ref(workdir, ref):
    """Полный SHA коммита, на который указывает ref; нет — None."""
    p = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "--verify",
         f"{ref}^{{commit}}"],
        capture_output=True, text=True)
    if p.returncode != 0:
        return None
    sha = p.stdout.strip().lower()
    if len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha):
        return sha
    return None


def head_sha(workdir):
    """SHA, на котором стоит чекаут; git отказал — None."""
    p = subprocess.run(["git", "-C", str(workdir), "rev-parse", "HEAD"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return p.stdout.strip().lower() or None


# Игнорируемое, что не считается кодом смены: окружение рецепта в корне
# чекаута и кэши интерпретаторов и линтеров на любой глубине. Всё прочее
# игнорируемое (локальный тест, conftest, скрипт) — изменение поверх SHA.
IGNORED_ENV_ROOTS = frozenset({".venv"})
IGNORED_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache",
                                ".mypy_cache", ".ruff_cache", ".hypothesis"})


def _ignored_allowed(path):
    parts = [x for x in path.rstrip("/").split("/") if x]
    if not parts:
        return False
    if parts[0] in IGNORED_ENV_ROOTS:
        return True
    return any(x in IGNORED_CACHE_DIRS for x in parts)


def worktree_changes(workdir):
    """Изменения поверх коммита: правки, индекс, неотслеживаемые файлы и
    игнорируемые, кроме окружения и кэшей (IGNORED_*). Пусто — чекаут ровно
    на коммите. git отказал — None: чистоту доказать нечем."""
    p = subprocess.run(["git", "-C", str(workdir), "status", "--porcelain",
                        "--untracked-files=all"],
                       capture_output=True, text=True)
    # Игнорируемые — отдельным вызовом в режиме matching: путь ровно того
    # файла или каталога, что совпал с правилом (каталог .venv одной
    # строкой, а не каждый его файл; локальный тест — своим путём, а не
    # свёрнутым каталогом tests/).
    q = subprocess.run(["git", "-C", str(workdir), "status", "--porcelain",
                        "--ignored=matching", "--untracked-files=all"],
                       capture_output=True, text=True)
    # Флаги индекса assume-unchanged (строчная буква в ls-files -v) и
    # skip-worktree (S или s) прячут правку файла от git status: такой файл
    # считается изменением, чистоту по нему доказать нечем.
    f = subprocess.run(["git", "-C", str(workdir), "ls-files", "-v"],
                       capture_output=True, text=True)
    if p.returncode != 0 or q.returncode != 0 or f.returncode != 0:
        return None
    changes = [ln for ln in p.stdout.splitlines() if ln.strip()]
    changes += [ln for ln in q.stdout.splitlines()
                if ln.startswith("!! ") and not _ignored_allowed(ln[3:])]
    changes += [f"флаг индекса {ln}" for ln in f.stdout.splitlines()
                if ln[:1].islower() or ln[:1] == "S"]
    return changes


def origin_url(workdir):
    """URL origin или None; без origin проверка не нужна."""
    p = subprocess.run(["git", "-C", str(workdir), "remote", "get-url",
                        "origin"], capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def _origin_matches(url, repo):
    norm = url.replace(":", "/").replace("\\", "/")
    if norm.endswith(".git"):
        norm = norm[:-len(".git")]
    return norm == repo or norm.endswith("/" + repo)


def _read_offhost(path):
    """Pin each directory before descending. Never follow a link or block on a FIFO."""
    path = path.absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            if part == "..":
                raise ValueError
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        parent = os.fstat(directory)
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 65536):
                raise ValueError
            payload = os.read(fd, 65537)
            if len(payload) != info.st_size:
                raise ValueError
        finally:
            os.close(fd)
    finally:
        os.close(directory)

    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    return json.loads(payload.decode("utf-8"), object_pairs_hook=unique_fields)


def _offhost_timestamp(path, repo):
    if repo != "shopware":
        raise ValueError
    raw = _read_offhost(path)
    if not isinstance(raw, dict) or raw.get("status") != "offhost_complete":
        raise ValueError
    ts = raw.get("snapshot_epoch")
    tables = raw.get("tables")
    run_id = raw.get("run_id")
    if (type(ts) is not int or ts <= 0 or type(tables) is not int or tables <= 0
            or not isinstance(run_id, str) or not run_id.strip()
            or raw.get("snapshot_utc") != datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")):
        raise ValueError
    for key in ("source_snapshot_id", "snapshot_id", "dump_snapshot_id", "dump_sha256"):
        if key == "dump_snapshot_id" and key not in raw:
            continue
        value = raw.get(key)
        sizes = (64,) if key == "dump_sha256" else (8, 64)
        if not isinstance(value, str) or len(value) not in sizes or not re.fullmatch("[0-9a-fA-F]+", value):
            raise ValueError
    return ts


def build_backup_executor(receipt_path, repo, sha, now):
    """Исполнитель копии: чтение одной квитанции, ничего не пишет."""
    def backup():
        try:
            path = Path(receipt_path)
            if path.name == "offhost_complete.json":
                try:
                    ts = _offhost_timestamp(path, repo)
                except (OSError, ValueError, OverflowError, RecursionError):
                    return _receipt(STEP_BACKUP, repo, sha, "Invalid or unavailable Shopware offhost receipt")
            else:
                raw = json.loads(path.read_text(encoding="utf-8"))
                ts = raw.get("timestamp") if isinstance(raw, dict) else None
        except OSError:
            return _receipt(STEP_BACKUP, repo, sha,
                            f"квитанции копии нет: {receipt_path}")
        except ValueError:
            return _receipt(STEP_BACKUP, repo, sha,
                            f"квитанция копии непонятная: не JSON "
                            f"({receipt_path})")
        if (isinstance(ts, bool) or not isinstance(ts, (int, float))
                or not math.isfinite(ts)):
            return _receipt(STEP_BACKUP, repo, sha,
                            "квитанция копии непонятная: ждётся JSON с "
                            "полем timestamp (эпоха, секунды)")
        age = now - ts
        if age > BACKUP_MAX_AGE_S:
            return _receipt(STEP_BACKUP, repo, sha,
                            f"копия несвежая: {age / 3600:.0f} ч назад "
                            f"(порог {BACKUP_MAX_AGE_S // 3600} ч)")
        if age < -BACKUP_CLOCK_SKEW_S:
            return _receipt(STEP_BACKUP, repo, sha,
                            "квитанция копии из будущего: timestamp позже "
                            "начала смены")
        return _receipt(STEP_BACKUP, repo, sha, True)
    return backup


def extract_bash_recipe(doc_path, section):
    """Первый bash-блок раздела; отступ списка снят, содержимое дословно.
    Раздела или блока нет — None."""
    try:
        lines = Path(doc_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    in_section = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if in_section:
            if stripped.startswith("```bash"):
                block = []
                for inner in lines[i + 1:]:
                    if inner.strip() == "```":
                        return textwrap.dedent("\n".join(block))
                    block.append(inner)
                return None  # блок не закрыт
            if line.startswith("## ") and stripped != section:
                return None  # раздел кончился, блока не было
        elif stripped == section:
            in_section = True
    return None


MAIL_WORKDIR = Path.home() / "Dev/shopware-night"


def _mail_source_allowed(workdir, sha):
    """Route a config path only to the local detached Shopware suite.

    This is a routing check, not isolation from other processes of the same UID.
    The private test owns validation of the config and fixture hashes.
    """
    if (socket.gethostname() != "hw-work" or Path(workdir) != MAIL_WORKDIR
            or Path(workdir).resolve() != MAIL_WORKDIR
            or any(k in ("CI", "GITHUB_ACTIONS") or k.startswith("RUNNER_") for k in os.environ)):
        return False
    detached = subprocess.run(["git", "-C", str(workdir), "symbolic-ref", "-q", "HEAD"],
                              capture_output=True)
    return (detached.returncode == 1 and bool(sha)
            and origin_url(workdir) == "https://github.com/Vostos007/shopware.git"
            and head_sha(workdir) == sha == resolve_ref(workdir, "refs/remotes/origin/main")
            and worktree_changes(workdir) == [])


def build_full_executor(workdir, repo, sha, *, mail_live=False):
    """Исполнитель полного набора: одна точка входа под hw-permit."""
    def run_full():
        recipe = None
        if repo in RECIPE_REPOS:
            recipe = extract_bash_recipe(Path(workdir) / RECIPE_DOC,
                                         RECIPE_SECTION)
        if recipe is None:
            return _receipt(STEP_FULL, repo, sha,
                            f"для {repo} нет описанной точки входа полного "
                            f"набора ({RECIPE_DOC}, раздел «Hollywool: pytest "
                            "и pre-commit»)")
        argv = [PERMIT, "run", "--kind", "tests", "--", "bash", "-c", recipe]
        # Свежий пустой каталог байткода вне чекаута: Python и pytest тогда не
        # читают оставшиеся __pycache__ (старый .pyc того же размера и mtime
        # исполнился бы вместо исходника SHA), после смены каталог удаляется.
        try:
            with tempfile.TemporaryDirectory(prefix="night-pycache-") as cache:
                env = dict(os.environ, PYTHONPYCACHEPREFIX=cache)
                for key in ("HW_MAIL_LIVE_CONFIG", "HW_MAIL_LIVE_DIR", "HW_MAIL_LIVE_SHA256"):
                    env.pop(key, None)
                if mail_live:
                    if repo != "shopware" or not _mail_source_allowed(workdir, sha):
                        return _receipt(STEP_FULL, repo, sha, "Unverified local mail fixture context")
                    env["HW_MAIL_LIVE_CONFIG"] = str(
                        Path.home() / ".config/hw-run/shopware-mail-live/night.env")
                proc = subprocess.run(argv, cwd=str(workdir), env=env)
        except OSError as e:
            return _receipt(STEP_FULL, repo, sha,
                            f"полный набор не запустился: {e}")
        if proc.returncode == 0:
            return _receipt(STEP_FULL, repo, sha, True)
        return _receipt(STEP_FULL, repo, sha,
                        f"полный набор красный, код {proc.returncode}")
    return run_full


def _not_implemented(step, repo, sha):
    def run(*args):
        return _receipt(step, repo, sha,
                        f"шаг {step} не реализован: исполнитель работает "
                        "только наблюдением")
    return run


def write_atomic(out_path, data):
    """Итог на диск: tmp в том же каталоге + rename."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.name}.tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, out)


def _short_repo_name(repo):
    """owner/name → имя для квитанций и долга (ci_debt не терпит слэшей)."""
    if "/" in repo:
        owner, _, name = repo.partition("/")
        if not owner or not name or "/" in name:
            return None
        return name
    return repo


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="night-shift-run", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True,
                        help="репозиторий owner/name (или просто имя)")
    parser.add_argument("--workdir", required=True,
                        help="путь чекаута, в котором идёт ночь")
    parser.add_argument("--ref", required=True,
                        help="ветка или SHA: ночь идёт на них, не на main")
    parser.add_argument("--out", required=True,
                        help="файл JSON под итог (утренний отчёт --night)")
    parser.add_argument("--backup-receipt", required=True,
                        help="Shopware offhost_complete.json or a legacy timestamp receipt, at most 24 h old")
    parser.add_argument("--mail-live", action="store_true",
                        help="Pass the private mail fixture config path to the HWwork suite")
    parser.add_argument("--apply", action="store_true",
                        help="не реализован: режим записи отдельное решение")
    parser.add_argument("--fail-on-red", action="store_true",
                        help="Return 1 after saving a failed full-suite receipt")
    args = parser.parse_args(argv)

    if args.apply:
        print("ОТКАЗ: --apply не реализован; исполнитель ночной смены "
              "работает только наблюдением, включение записи — отдельное "
              "решение владельца", file=sys.stderr)
        return 2

    name = _short_repo_name(args.repo)
    if name is None or not _repo_ok(name):
        print(f"ОТКАЗ: --repo ждёт owner/name или имя без слэшей, "
              f"получено {args.repo!r}", file=sys.stderr)
        return 2
    workdir = Path(args.workdir).expanduser()
    if not workdir.is_dir():
        print(f"ОТКАЗ: чекаут не найден: {workdir}", file=sys.stderr)
        return 2

    sha = resolve_ref(workdir, args.ref)
    if sha is None:
        print(f"ОТКАЗ: ref {args.ref!r} не найден в {workdir}",
              file=sys.stderr)
        return 2
    head = head_sha(workdir)
    if head != sha:
        print(f"ОТКАЗ: чекаут стоит на {str(head)[:12]}, а ref {args.ref} "
              f"указывает на {sha[:12]}; гоняется то, что стоит в чекауте, "
              "перейдите на ref", file=sys.stderr)
        return 2
    changes = worktree_changes(workdir)
    if changes is None or changes:
        shown = ", ".join(changes[:5]) if changes else "git status отказал"
        print(f"ОТКАЗ: в чекауте есть изменения поверх {sha[:12]} ({shown}); "
              "квитанция назвала бы SHA коммита, а выполнилось бы другое",
              file=sys.stderr)
        return 2
    url = origin_url(workdir)
    if url is not None and not _origin_matches(url, args.repo):
        print(f"ОТКАЗ: origin ({url}) не совпадает с --repo {args.repo}",
              file=sys.stderr)
        return 2

    now = time.time()
    # started_at — момент начала смены до run_shift (ISO UTC): утренняя строка
    # итога ночи берёт ночь файла по этому полю, а не по mtime
    started_at = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
    try:
        result = run_shift(
            name, sha, _RISKY,
            backup=build_backup_executor(args.backup_receipt, name, sha, now),
            run_full=build_full_executor(workdir, name, sha, mail_live=args.mail_live),
            repair=_not_implemented(STEP_REPAIR, name, sha),
            rollback=_not_implemented(STEP_ROLLBACK, name, sha),
            record=_not_implemented(STEP_RECORD, name, sha),
            observe=True)
    except ValueError as e:
        print(f"ОТКАЗ: {e}", file=sys.stderr)
        return 2
    result["ref"] = args.ref
    result["started_at"] = started_at
    try:
        write_atomic(args.out, result)
    except OSError as e:
        print(f"ОТКАЗ: итог не записан ({e})", file=sys.stderr)
        return 2
    print(f"ночная смена (наблюдение): {name}@{sha[:12]}, ref {args.ref}, "
          f"итог: {args.out}")
    if args.fail_on_red:
        full = [row for row in result["steps"] if row["step"] == STEP_FULL]
        if len(full) != 1 or full[0]["result"] is not True:
            print("Nightly full suite failed, see the saved receipt", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
