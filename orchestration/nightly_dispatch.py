#!/usr/bin/env python3
"""nightly_dispatch: надёжный запуск ночного полного набора (E1).

GitHub schedule задерживал и терял запуски nightly.yml: с 09.12 полный набор по
cron не шёл ни разу. Поэтому запуск теперь делает локальный systemd-таймер
hw-nightly-dispatch.timer (01:00 Europe/Paris) подкомандой `dispatch`. Утренняя
строка об итоге — задача #806 со своим контрактом. Юниты и скрипт установки — в
orchestration/systemd-user/; расписание ночи — tools/README.md.

dispatch (один полный прогон на ночь):
- ключ ночи — дата утра, когда окно [23:00, 07:00) Europe/Paris закрывается:
  23:30 10.12 и 01:00 11.12 — одна ночь «2026-12-11»;
- состояние — ~/.local/state/hw-night/agents/id-<id репозитория в GitHub>/<ночь>.json (домашний каталог из passwd, XDG_STATE_HOME не читается) (каталог 0700, файл
  0600, запись атомарно tmp+rename под flock на <ночь>.lock рядом: второй
  запуск ждёт освобождения);
- квитанция с run_id уже есть — ничего не делать, код 0;
- SHA main (git ls-remote, при сбое gh api) — в квитанцию;
- сначала поиск уже созданного запуска этой ночи по gh run list (event
  workflow_dispatch, createdAt внутри окна ночи: ответ прошлого dispatch мог
  потеряться) — найден записывается без второго запуска;
- иначе один POST workflow_dispatch nightly.yml на main через gh api (без force), затем до
  POLL_BUDGET_S опрос run list за запуском, созданным после отметки отправки;
  записывается квитанция state=dispatched; не нашёлся — state=
  dispatch_unconfirmed с причиной, код ≠ 0;
- новый запрос — только в [23:00, 05:30) Paris (запас до 07:00 на сеть); вне окна
  [23:00, 07:00) — отказ без запуска (страховка от ручного
  дневного прогона), код ≠ 0.

Все внешние вызовы (gh, git) — через одну подменяемую обёртку
_run(argv, timeout); время — параметр now, живое время только в CLI. stdlib. Денег, заказов и секретов
не касается: чтение состояния GitHub Actions и запись своих каталогов.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import pwd
import stat
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Paris")
DEFAULT_REPO = "Vostos007/hollywool-agents"
WORKFLOW = "nightly.yml"
# Окно полного набора — то же, что в nightly.yml (канон ci-flow), а не окно
# тишины 22:00-07:00 сторожа регулярных дел: там другой смысл.
WINDOW_START_HOUR = 23
WINDOW_END_HOUR = 7

POLL_BUDGET_S = 180.0          # сколько ждать появления запуска после отправки
POLL_INTERVAL_S = 15.0
CLOCK_SKEW_S = 120.0           # допуск расхождения часов GitHub и хоста
GH_TIMEOUT_S = 60.0
LS_REMOTE_TIMEOUT_S = 60.0

RUN_LIST_LIMIT = 100


# --- общие помощники ------------------------------------------------------------------------------


def _run(argv, timeout=None) -> tuple[int, str, str]:
    """Единственная точка внешних вызовов: gh, git. Тесты её подменяют."""
    argv = [str(a) for a in argv]
    try:
        proc = subprocess.run(argv, timeout=timeout, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              check=False)
    except subprocess.TimeoutExpired:
        return 124, "", "таймаут"
    except OSError as exc:
        return 127, "", f"{exc.__class__.__name__}: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


def _to_paris(now: datetime) -> datetime:
    """Naive now считается уже парижским, aware переводится в Paris."""
    return now.astimezone(TZ) if now.tzinfo else now.replace(tzinfo=TZ)


def night_key(now: datetime) -> str:
    """Ключ ночи — дата утра, когда окно закрывается в 07:00 Paris.

    23:30 10.12 и 01:00 11.12 — одна ночь «2026-12-11»; 07:30 11.12 — ночь
    «сегодня» (закончилась этим утром)."""
    paris = _to_paris(now)
    if paris.hour >= WINDOW_START_HOUR:
        paris += timedelta(days=1)
    return paris.date().isoformat()


def _in_window(now: datetime) -> bool:
    hour = _to_paris(now).hour
    return hour >= WINDOW_START_HOUR or hour < WINDOW_END_HOUR


SEND_DEADLINE = (5, 30)   # новый запрос — не позже 05:30 Paris (запас 1,5 ч до 07:00)


def _may_send(now: datetime) -> bool:
    """Отправлять новый запрос можно в [23:00, 05:30): сеть, DNS и TLS не должны увести
    POST за 07:00 (ревью #805). Набору нужно ~30 мин — позже 05:30 смысла и так мало."""
    paris = _to_paris(now)
    if not _in_window(now):
        return False
    return not (paris.hour < WINDOW_END_HOUR and (paris.hour, paris.minute) >= SEND_DEADLINE)


def _unsafe_state_parent(directory: Path) -> Path | None:
    """Первый каталог от домашнего до directory, через который посторонний может
    подменить дерево (а с ним замок и маркер): символическая ссылка, владелец не мы,
    либо родитель доступен на запись группе или всем — sticky не спасает (ревью #805).
    None — дерево наше."""
    home = _home()
    chain = [directory, *[p for p in directory.parents if p == home or home in p.parents]]
    if chain[-1] != home:
        return directory
    for path in chain:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
            return path
        if path != home:
            parent = os.lstat(path.parent)
            if parent.st_mode & 0o022:
                return path.parent
    return None


def _night_window(night: str) -> tuple[datetime, datetime]:
    """Границы ночи [23:00, 07:00) Paris по ключу (дате утра закрытия)."""
    end = datetime.fromisoformat(night).replace(hour=WINDOW_END_HOUR, tzinfo=TZ)
    return end - timedelta(hours=8), end


def _home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _state_base() -> Path:
    """Одна база квитанций на пользователя — ~/.local/state домашнего каталога из passwd,
    без XDG_STATE_HOME: ручной запуск из оболочки и таймер видят один маркер (ревью #805)."""
    return _home() / ".local" / "state"


REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _check_repo_name(repo: str) -> None:
    if not REPO_RE.fullmatch(repo) or any(part in (".", "..") for part in repo.split("/")):
        raise ValueError(f"репозиторий не в виде OWNER/NAME: {repo!r}")


def _repo_id(repo: str) -> int | None:
    """Числовой id репозитория в GitHub: не меняется при переименовании и смене
    регистра — по нему ключ квитанции и замка (ревью #805)."""
    rc, out, _err = _run(["gh", "api", f"repos/{repo}", "--jq", ".id"], timeout=GH_TIMEOUT_S)
    text = out.strip() if rc == 0 else ""
    return int(text) if text.isdigit() and int(text) > 0 else None


def _agents_dir(repo_id: int) -> Path:
    """Квитанции — отдельно на каждый репозиторий (по id): форк, другой регистр или
    переименование не подменяют и не раздваивают квитанцию."""
    return _state_base() / "hw-night" / "agents" / f"id-{int(repo_id)}"


def _mkdir_durable(path: Path) -> None:
    """Создать недостающие каталоги (0700) и сбросить на диск запись о каждом новом в
    его родителе: иначе после отключения питания пропадёт и каталог, и маркер в нём."""
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for new in reversed(missing):
        try:
            os.mkdir(new, 0o700)
        except FileExistsError:
            st = os.lstat(new)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise  # подложено между проверкой и mkdir — не идём по нему (ревью #805)
    # Родители сбрасываются всегда, а не только созданные здесь: каталог мог создать
    # соседний процесс, не успевший сделать fsync (ревью #805). Цепочка — до базы состояния.
    # Цепочка — до корня ФС: база состояния может лежать в ещё не сброшенном каталоге.
    for parent in [path, *path.parents]:
        if parent == parent.parent:
            break
        dir_fd = os.open(parent.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _prepare_state_dir(directory: Path) -> Path | None:
    """Создать каталог состояния ночи с правами 0700. Возвращает небезопасный каталог
    (симлинк, чужой владелец или запись группе/всем), если он есть: тогда ничего не создано."""
    # Сначала проверка уже существующей части пути, и только потом mkdir и chmod:
    # через симлинк в общий каталог ничего не создаётся и не меняется (ревью #805).
    existing = directory
    while not os.path.lexists(existing) and existing != existing.parent:
        existing = existing.parent
    unsafe = _unsafe_state_parent(existing)
    if unsafe is None and existing != directory:
        # existing станет родителем новых каталогов — его собственная запись тоже важна
        mode = os.lstat(existing).st_mode
        if mode & 0o022:
            unsafe = existing
    if unsafe is None:
        _mkdir_durable(directory)
        unsafe = _unsafe_state_parent(directory)
    if unsafe is None and os.lstat(directory).st_mode & 0o022:
        # в каталог квитанций уже мог писать посторонний (подложить замок или квитанцию)
        unsafe = directory
    if unsafe is None:
        os.chmod(directory, 0o700)
    return unsafe


class ReceiptUnreadable(Exception):
    """Квитанция есть, но не читается: решать «отправлять ли» по ней нельзя."""


def _read_receipt(path: Path):
    """Нет файла — None; есть, но ошибка чтения или не JSON — ReceiptUnreadable
    (иначе временный EIO выглядел бы как «отправки не было» — ревью #805)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ReceiptUnreadable(f"{type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ReceiptUnreadable(f"не JSON: {exc}") from exc
    # Файл есть — это след попытки; без полей квитанции решать по нему нельзя (ревью #805)
    if not isinstance(data, dict) or not data.get("night"):
        raise ReceiptUnreadable("файл без полей квитанции")
    return data


def _write_private(path: Path, text: str) -> None:
    """Атомарная запись (tmp+rename) с правами 0600 в каталоге 0700."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # Каталог тоже на диск: без этого rename (и маркер «отправка начата») может пропасть
    # при отключении питания — и следующая попытка отправит второй запуск (ревью #805).
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)

def _write_json_private(path: Path, value) -> None:
    _write_private(path, json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


@contextlib.contextmanager
def _lock(path: Path, *, wait: bool = True):
    """flock на файле блокировки; второй запуск ждёт освобождения (wait=False — BlockingIOError)."""
    # O_NOFOLLOW: подложенный симлинк вместо файла замка — ошибка, а не чужой inode (ревью #805)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _is_sha(text) -> bool:
    return (isinstance(text, str) and len(text) in (40, 64)
            and all(c in "0123456789abcdef" for c in text))


def _main_sha(repo: str) -> str | None:
    """Полный SHA main: git ls-remote, при сбое — gh api."""
    rc, out, _err = _run(["git", "ls-remote", f"https://github.com/{repo}.git",
                          "refs/heads/main"], timeout=LS_REMOTE_TIMEOUT_S)
    if rc == 0 and out.split():
        sha = out.split()[0].strip().lower()
        if _is_sha(sha):
            return sha
    rc, out, _err = _run(["gh", "api", f"repos/{repo}/commits/main", "--jq", ".sha"],
                         timeout=GH_TIMEOUT_S)
    if rc == 0 and _is_sha(out.strip().lower()):
        return out.strip().lower()
    return None


RUNS_JQ = ("[.workflow_runs[] | {databaseId: .id, headSha: .head_sha, headBranch: .head_branch,"
           " createdAt: .created_at, status, conclusion, url: .html_url, attempt: .run_attempt}]")


def _run_list_argv(repo_api: str) -> list[str]:
    """Запуски workflow_dispatch ветки main, до RUN_LIST_LIMIT последних. repo_api —
    repositories/<id>: адрес по id, а не по имени — переименование и чужое прежнее имя
    не уводят поиск в другой репозиторий (ревью #805)."""
    return ["gh", "api",
            f"{repo_api}/actions/workflows/{WORKFLOW}/runs"
            f"?event=workflow_dispatch&branch=main&per_page={RUN_LIST_LIMIT}",
            "--jq", RUNS_JQ]


def _parse_runs(out: str) -> list | None:
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return data if isinstance(data, list) else None


def _created_at(run) -> datetime | None:
    if not isinstance(run, dict):
        return None
    raw = run.get("createdAt")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _usable(run) -> bool:
    """Запуск, который можно записать в квитанцию: есть id, время создания и это ветка
    main (ручной запуск nightly.yml с другой ветки — не прогон main, ревью #805)."""
    return (isinstance(run, dict) and isinstance(run.get("databaseId"), int)
            and run["databaseId"] > 0 and _created_at(run) is not None
            and run.get("headBranch") == "main")


# --- dispatch -------------------------------------------------------------------------------------


def _receipt_from_run(night, repo, run, expected_sha, now, note=None) -> dict:
    receipt = {
        "night": night,
        "repo": repo,
        "run_id": run.get("databaseId"),
        "attempt": run.get("attempt"),
        "url": run.get("url"),
        "head_sha": run.get("headSha"),
        "expected_sha": expected_sha,
        "dispatched_at": _to_paris(now).isoformat(),
        "state": "dispatched",
    }
    if note:
        receipt["note"] = note
    return receipt


def _unconfirmed_receipt(night, repo, expected_sha, now, reason) -> dict:
    return {
        "night": night,
        "repo": repo,
        "expected_sha": expected_sha,
        "dispatched_at": _to_paris(now).isoformat(),
        "state": "dispatch_unconfirmed",
        "reason": reason,
    }


def _find_run_in_window(repo: str, night: str) -> tuple[bool, dict | None, dict | None]:
    """Поиск уже созданного запуска ночи (ответ dispatch мог потеряться).

    (ok, run, daytime candidate): ok=False — gh run list не выполнен; run=None — подходящих нет.
    Берётся самый поздний запуск внутри окна ночи."""
    rc, out, _err = _run(_run_list_argv(repo), timeout=GH_TIMEOUT_S)
    if rc != 0:
        return False, None, None
    runs = _parse_runs(out)
    if runs is None:
        return False, None, None
    start, end = _night_window(night)
    best, best_at = None, None
    day_start = start.replace(hour=WINDOW_END_HOUR)
    daytime, daytime_at = None, None
    for run in runs:
        if not _usable(run):
            continue
        created = _created_at(run)
        if start <= created < end and (best_at is None or created > best_at):
            best, best_at = run, created
        elif day_start <= created < start and (daytime_at is None or created > daytime_at):
            daytime, daytime_at = run, created
    return True, best, daytime


def _poll_new_run(repo: str, sent_at: datetime, budget_s: float,
                  interval_s: float) -> dict | None:
    """Опрос run list до budget_s: запуск, созданный не раньше sent_at (минус
    допуск сходимости часов). Сразу после отправки делается одна
    проверка, дальше — не чаще раза в interval_s."""
    not_before = sent_at - timedelta(seconds=CLOCK_SKEW_S)
    deadline = time.monotonic() + budget_s
    while True:
        rc, out, _err = _run(_run_list_argv(repo), timeout=GH_TIMEOUT_S)
        runs = _parse_runs(out) if rc == 0 else None
        best, best_at = None, None
        for run in runs or []:
            if not _usable(run):
                continue
            created = _created_at(run)
            if created >= not_before and (best_at is None or created > best_at):
                best, best_at = run, created
        if best is not None:
            return best
        if time.monotonic() + interval_s >= deadline:
            return None
        time.sleep(interval_s)


AGENTS_JOBS = ("window-check", "full-suite (1/2)", "full-suite (2/2)")


def batch_jobs():
    """Private, operator-installed inventory shared by dispatch and morning verification."""
    if "HW_NIGHTLY_BATCH" not in os.environ:
        return {}
    path = _home() / ".config/hw-run/nightly-repos.json"
    if _unsafe_state_parent(path) or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("unsafe nightly inventory")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError("missing nightly inventory")
    result = {}
    reserved = {DEFAULT_REPO.lower(), "vostos007/shopware", "vostos007/hollywool-ru"}
    for repo, job in data.items():
        _check_repo_name(repo)
        jobs = job if isinstance(job, list) else [job]
        if (not repo.startswith("Vostos007/") or repo.lower() in reserved
                or not jobs or len(jobs) > 100 or any(
                    not isinstance(name, str)
                    or not re.fullmatch(r"suite / [a-zA-Z0-9_-]+(?: \([0-9]+\.[0-9]+\))?", name)
                    for name in jobs) or len(set(jobs)) != len(jobs)):
            raise ValueError("invalid nightly target")
        result[repo] = tuple(jobs)
        reserved.add(repo.lower())
    return result


def recovered_after_failure(job):
    return any(step.get("name") == "Nightly flaky recovery" and step.get("conclusion") != "skipped"
               for step in job.get("steps", []))


def verified_unchanged_run(repo_api, sha, receipt, run, repo=DEFAULT_REPO, jobs_required=AGENTS_JOBS):
    """Reuse only a previously recorded, still green, latest full run of this main SHA."""
    if not receipt or not _is_sha(sha) or receipt.get("repo") != repo:
        return False
    if receipt.get("head_sha") != sha or receipt.get("expected_sha") != sha:
        return False
    rid, attempt = receipt.get("run_id"), receipt.get("attempt")
    if any(type(n) is not int or n < 1 for n in (rid, attempt)):
        return False

    def read(path):
        rc, out, _ = run(["gh", "api", f"{repo_api}/{path}"])
        return json.loads(out) if not rc else None

    try:
        latest = read(f"actions/workflows/{WORKFLOW}/runs?branch=main&per_page=1")["workflow_runs"][0]
        if (latest["id"] != rid or latest["run_attempt"] != attempt or latest["head_sha"] != sha
                or latest["head_branch"] != "main" or latest["event"] != "workflow_dispatch"
                or latest["status"] != "completed" or latest["conclusion"] != "success"):
            return False
        data = read(f"actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100")
        jobs = data["jobs"]
        return (len(jobs) == data["total_count"] == len(jobs_required)
                and {job["name"] for job in jobs} == set(jobs_required)
                and all(job["status"] == "completed" and job["conclusion"] == "success"
                        and job["head_sha"] == sha and not recovered_after_failure(job) for job in jobs))
    except (ValueError, KeyError, TypeError, IndexError, OSError, AttributeError):
        return False


def reuse_previous_night(directory, night, repo_api, expected, now, repo, jobs_required):
    yesterday = (datetime.fromisoformat(night) - timedelta(days=1)).date().isoformat()
    try:
        previous = _read_receipt(directory / f"{yesterday}.json")
    except ReceiptUnreadable:
        return None
    if not previous or previous["night"] != yesterday or previous.get("state") not in ("dispatched", "reused"):
        return None
    if not verified_unchanged_run(repo_api, expected, previous, lambda args: _run(args, timeout=GH_TIMEOUT_S),
                                  repo, jobs_required):
        return None
    if _main_sha(repo) != expected:
        return None
    return {**previous, "night": night, "state": "reused", "verified_at": _to_paris(now).isoformat()}


def _idle_pool_hint(repo, repo_api, sha):
    """Offer a short-lived main-specific hint, never a permission or a test result."""
    if repo != DEFAULT_REPO or not sha or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return []
    started = int(time.time())
    rc, body, _ = _run(["gh", "api", f"{repo_api}/actions/runners?per_page=100"], timeout=10)
    if rc:
        return []
    try:
        data = json.loads(body)
        rows = data["runners"]
        if not isinstance(rows, list) or len(rows) != data["total_count"]:
            return []
        pool = {f"hw-ci-agents-{i}" for i in (1, 2, 3)}
        ids = set()
        seen = set()
        for row in rows:
            if row["name"] in seen:
                return []
            seen.add(row["name"])
            if row["name"] not in pool:
                continue
            labels = {item["name"] for item in row["labels"]}
            if (row["status"] != "online" or row["busy"] is not False
                    or not {"self-hosted", "hw-ci", "hw-ci-agents"} <= labels
                    or type(row["id"]) is not int or row["id"] <= 0):
                return []
            pool.remove(row["name"])
            ids.add(row["id"])
    except (ValueError, KeyError, TypeError):
        return []
    if pool or len(ids) != 3:
        return []
    return ["--raw-field", f"inputs[idle_pool]={sha}:{started}"]


def dispatch(now: datetime, repo: str = DEFAULT_REPO, *,
             poll_budget_s: float = POLL_BUDGET_S,
             poll_interval_s: float = POLL_INTERVAL_S,
             clock=None, jobs_required=None) -> int:
    """Запустить ночной полный набор; 0 — прогон этой ночи есть (запущен или
    уже был), иначе отказ."""
    if not _in_window(now):
        print(f"dispatch: {_to_paris(now).strftime('%H:%M')} Paris — вне окна "
              f"[{WINDOW_START_HOUR}:00, {WINDOW_END_HOUR}:00) — отказ без запуска",
              file=sys.stderr)
        return 1
    night = night_key(now)
    try:
        _check_repo_name(repo)
    except ValueError as exc:
        print(f"dispatch: {exc} — отказ без запуска", file=sys.stderr)
        return 1
    repo_id = _repo_id(repo)
    if repo_id is None:
        print(f"dispatch: id репозитория {repo} не получен — отказ без запуска", file=sys.stderr)
        return 1
    directory = _agents_dir(repo_id)
    repo_api = f"repositories/{repo_id}"   # POST и поиск — по id, как замок и квитанция
    unsafe = _prepare_state_dir(directory)
    if unsafe:
        print(f"dispatch: каталог состояния {unsafe} небезопасен (симлинк, чужой владелец "
              "или запись группе/всем) — отказ без запуска", file=sys.stderr)
        return 1
    with _lock(directory / f"{night}.lock"):
        receipt_path = directory / f"{night}.json"
        try:
            receipt = _read_receipt(receipt_path)
        except ReceiptUnreadable as exc:
            print(f"dispatch: квитанция ночи {night} не читается ({exc}) — отказ без запуска",
                  file=sys.stderr)
            return 1
        if isinstance(receipt, dict) and receipt.get("run_id"):
            print(f"ночь {night}: квитанция уже есть (run {receipt['run_id']}) — "
                  "один полный прогон на ночь, ничего не делаю")
            return 0
        expected = _main_sha(repo)
        if expected is None:
            print("dispatch: SHA main не получен (ls-remote и gh api не ответили) — "
                  "отказ без запуска", file=sys.stderr)
            return 1
        ok, found, daytime = _find_run_in_window(repo_api, night)
        if not ok:
            print("dispatch: gh run list не выполнен — отказ без запуска "
                  "(нельзя исключить уже созданный прогон)", file=sys.stderr)
            return 1
        if found is not None:
            _write_json_private(receipt_path, _receipt_from_run(
                night, repo, found, expected, now,
                note="найден по run list (ответ dispatch мог потеряться), не запущен повторно"))
            print(f"ночь {night}: найден уже созданный запуск run "
                  f"{found['databaseId']} — записан без второго dispatch")
            return 0
        # Отправка — не больше одной за ночь: была попытка (квитанция без run_id) —
        # GitHub мог принять запрос, а запуск ещё не виден; второй запрос не шлём (ревью #805).
        if isinstance(receipt, dict) and receipt.get("send_attempted_at"):
            print(f"ночь {night}: отправка уже была ({receipt['send_attempted_at']}), запуск в "
                  "run list не виден — второй запрос не шлю", file=sys.stderr)
            return 1
        if repo == DEFAULT_REPO:
            jobs_required = AGENTS_JOBS
        if jobs_required and receipt is None:
            reused = reuse_previous_night(directory, night, repo_api, expected, now, repo, jobs_required)
            # A full manual run of this same nightly workflow can already cover
            # main. A push, a PR result or a partial job list never qualifies.
            if (not reused and daytime and daytime.get("status") == "completed"
                    and daytime.get("conclusion") == "success" and daytime.get("headSha") == expected):
                candidate = _receipt_from_run(night, repo, daytime, expected, now)
                if (verified_unchanged_run(repo_api, expected, candidate,
                                           lambda args: _run(args, timeout=GH_TIMEOUT_S),
                                           repo, jobs_required) and _main_sha(repo) == expected):
                    reused = {**candidate, "state": "reused", "verified_at": _to_paris(now).isoformat(),
                              "note": "verified daytime full workflow on unchanged main"}
            if reused:
                _write_json_private(receipt_path, reused)
                print(f"Unchanged main {expected}, verified nightly run {reused['run_id']}")
                return 0
        hint = _idle_pool_hint(repo, repo_api, expected)
        # Окно — по часам непосредственно перед отправкой: ожидание flock и сети могло
        # увести за 07:00 (ревью #805).
        fresh = (clock or (lambda: now))()
        # Не только окно, но и та же ночь: приостановка с 06:59 до 23:01 открывает окно
        # уже следующей ночи, а квитанция и замок — прежней (ревью #805).
        if not _may_send(fresh) or night_key(fresh) != night:
            print(f"dispatch: {_to_paris(fresh).strftime('%H:%M')} Paris перед отправкой — "
                  "окно закрылось, отказ без запуска", file=sys.stderr)
            return 1
        sent_at = _to_paris(fresh)
        marker = _unconfirmed_receipt(night, repo, expected, sent_at, "отправка начата")
        marker["send_attempted_at"] = sent_at.isoformat()
        _write_json_private(receipt_path, marker)
        # Запись маркера с fsync могла пересечь 07:00 — проверка окна ещё раз, уже после
        # записи (ревью #805). Остаток гонки (микросекунды до gh) закрывает сам nightly.yml:
        # window-check и повторная проверка окна на старте каждого шарда.
        after = (clock or (lambda: now))()
        if not _may_send(after) or night_key(after) != night:
            closed = _unconfirmed_receipt(night, repo, expected, sent_at,
                                          "окно закрылось до отправки — запрос не отправлен")
            _write_json_private(receipt_path, closed)
            print(f"dispatch: {_to_paris(after).strftime('%H:%M')} Paris после записи маркера — "
                  "окно закрылось, отказ без запуска", file=sys.stderr)
            return 1
        # Один POST в REST API, без предварительного запроса метаданных, который
        # делает gh workflow run: иначе ответ после 07:00 увёл бы отправку в день (ревью #805).
        rc, _out, err = _run(["gh", "api", "--method", "POST",
                              f"{repo_api}/actions/workflows/{WORKFLOW}/dispatches",
                              "--raw-field", "ref=main", *hint], timeout=GH_TIMEOUT_S)
        if rc != 0:
            reason = " ".join((err or "POST dispatches не выполнен").split()[:20]) or "неизвестно"
            failed = _unconfirmed_receipt(night, repo, expected, sent_at, f"POST dispatches: {reason}")
            failed["send_attempted_at"] = sent_at.isoformat()
            _write_json_private(receipt_path, failed)
            print(f"dispatch: POST dispatches не выполнен ({reason}) — "
                  "dispatch_unconfirmed", file=sys.stderr)
            return 1
        run = _poll_new_run(repo_api, sent_at, poll_budget_s, poll_interval_s)
        if run is None:
            lost = _unconfirmed_receipt(night, repo, expected, sent_at,
                                        f"запуск не найден в run list за {int(poll_budget_s)} с после отправки")
            lost["send_attempted_at"] = sent_at.isoformat()
            _write_json_private(receipt_path, lost)
            print(f"dispatch: запуск не найден в run list за {int(poll_budget_s)} с — "
                  "dispatch_unconfirmed", file=sys.stderr)
            return 1
        _write_json_private(receipt_path, _receipt_from_run(night, repo, run, expected, now))
        print(f"ночь {night}: запрошен полный набор, run {run['databaseId']} — {run.get('url')}")
        return 0


MAX_REFRESHES = 3                       # свежих полных прогонов за ночь сверх первого
REFRESH_LOST_AFTER = timedelta(minutes=30)   # столько ждём, пока отправленный запрос станет виден


def _runs_tonight(repo_api: str, night: str) -> list | None:
    """Прогоны main этой ночи от старых к новым; None — GitHub не ответил."""
    rc, out, _err = _run(_run_list_argv(repo_api), timeout=GH_TIMEOUT_S)
    runs = _parse_runs(out) if rc == 0 else None
    if runs is None:
        return None
    start, end = _night_window(night)
    return sorted((run for run in runs if _usable(run) and start <= _created_at(run) < end), key=_created_at)


def _new_runs(runs: list, seen: list, sent_at: datetime) -> list:
    """Прогоны, которые мог создать запрос sent_at: раньше не видели и созданы не до него."""
    not_before = sent_at - timedelta(seconds=CLOCK_SKEW_S)
    return [run for run in runs if run["databaseId"] not in seen and _created_at(run) >= not_before]


def _refresh_state(path: Path) -> tuple[int, datetime | None, list]:
    """Счётчик ночи, время неподтверждённого запроса и прогоны, видимые до него."""
    state = _read_receipt(path) or {}
    count, seen, sent_at = state.get("count", 0), state.get("seen", []), state.get("sent_at")
    if type(count) is not int or count < 0 or not isinstance(seen, list):
        raise ReceiptUnreadable("испорчен счётчик перепроверок")
    return count, datetime.fromisoformat(sent_at) if sent_at else None, seen


def refresh(now: datetime, repo: str = DEFAULT_REPO, *,
            poll_budget_s: float = POLL_BUDGET_S,
            poll_interval_s: float = POLL_INTERVAL_S, clock=None) -> int:
    """Перепроверить main, если он ушёл вперёд после завершённого прогона этой ночи.

    Первый прогон делает dispatch. Проверенным считается любой коммит, на котором этой ночью
    был прогон (зелёный или красный), и коммит, чью прошлую зелёную проверку dispatch признал
    действительной. Пока отправленный запрос не виден в GitHub, новый не уходит: какой коммит
    он взял, решает GitHub. Не показался за REFRESH_LOST_AFTER — потерян. Отметка и счётчик
    пишутся до отправки в отдельный файл; квитанция ночи меняется, только когда прогон найден."""
    if not _in_window(now):
        print(f"refresh {repo}: вне окна ночи — ничего не делаю")
        return 0
    night = night_key(now)
    _check_repo_name(repo)
    repo_id = _repo_id(repo)
    if repo_id is None:
        print(f"refresh: id репозитория {repo} не получен", file=sys.stderr)
        return 1
    directory, repo_api = _agents_dir(repo_id), f"repositories/{repo_id}"
    unsafe = _prepare_state_dir(directory)
    if unsafe:
        print(f"refresh: каталог состояния {unsafe} небезопасен", file=sys.stderr)
        return 1
    with _lock(directory / f"{night}.lock", wait=False):
        path, state_path = directory / f"{night}.json", directory / f"{night}.refresh.json"
        try:
            receipt = _read_receipt(path) or {}
            count, sent_at, seen = _refresh_state(state_path)
        except (ReceiptUnreadable, ValueError, TypeError) as exc:
            print(f"refresh {repo}: состояние не читается ({exc})", file=sys.stderr)
            return 1
        runs = _runs_tonight(repo_api, night)
        expected = _main_sha(repo) if runs is not None else None
        if expected is None:
            print(f"refresh {repo}: GitHub не ответил", file=sys.stderr)
            return 1
        reused = receipt.get("head_sha") if receipt.get("state") == "reused" else None
        if not runs and reused is None:
            print(f"refresh {repo}: прогона этой ночи нет — ничего не делаю")
            return 0

        def adopt(run):   # номера прогонов GitHub растут: неполный список не вернёт старую квитанцию
            if run["databaseId"] > (receipt.get("run_id") or 0):
                _write_json_private(path, _receipt_from_run(
                    night, repo, run, run.get("headSha"), now, note="более поздний прогон этой ночи"))

        if runs:
            adopt(runs[-1])
        busy = [run["databaseId"] for run in runs if run.get("status") != "completed"]
        if busy:
            print(f"refresh {repo}: прогон {busy[-1]} ещё идёт")
            return 0
        checked = {run.get("headSha"): run.get("conclusion") for run in runs}
        if reused is not None:
            checked.setdefault(reused, "success")
        if expected in checked:
            print(f"refresh {repo}: main {expected[:8]} уже проверен, итог {checked[expected]}")
            return 0
        fresh = (clock or (lambda: now))()
        if sent_at is not None and fresh - sent_at < REFRESH_LOST_AFTER \
                and not _new_runs(runs, seen, sent_at):
            print(f"refresh {repo}: запрос от {sent_at:%H:%M} ещё не виден в GitHub — второй не шлю")
            return 0
        if count >= MAX_REFRESHES or not _may_send(fresh) or night_key(fresh) != night:
            print(f"refresh {repo}: main {expected[:8]} не проверен, "
                  "проверка переносится на следующую ночь")
            return 0
        seen = [run["databaseId"] for run in runs]
        _write_json_private(state_path, {
            "night": night, "repo": repo, "state": "refresh",
            "count": count + 1, "sent_at": _to_paris(fresh).isoformat(), "seen": seen})
        after = (clock or (lambda: now))()
        if not _may_send(after) or night_key(after) != night:
            print(f"refresh {repo}: окно закрылось до отправки, перенос на следующую ночь")
            return 0
        rc, _out, err = _run(["gh", "api", "--method", "POST",
                              f"{repo_api}/actions/workflows/{WORKFLOW}/dispatches",
                              "--raw-field", "ref=main"], timeout=GH_TIMEOUT_S)
        if rc != 0:
            print(f"refresh {repo}: запрос не подтверждён ({' '.join((err or '').split()[:20])})",
                  file=sys.stderr)
            return 1
        deadline = time.monotonic() + poll_budget_s
        while True:
            new = _new_runs(_runs_tonight(repo_api, night) or [], seen, fresh)
            if new:
                adopt(new[-1])
                print(f"refresh {repo}: main {str(new[-1].get('headSha'))[:8]} проверяется, "
                      f"run {new[-1]['databaseId']}")
                return 0
            if time.monotonic() + poll_interval_s >= deadline:
                print(f"refresh {repo}: новый запуск не виден, проверю в следующий заход",
                      file=sys.stderr)
                return 1
            time.sleep(poll_interval_s)


# --- CLI --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nightly_dispatch.py",
        description="Запуск ночного полного набора (dispatch). Живое время берёт только CLI.")
    sub = parser.add_subparsers(dest="command", required=True)
    dispatch_cmd = sub.add_parser(
        "dispatch", help="запустить nightly.yml на main в окне ночи (таймер 01:00 Paris)")
    dispatch_cmd.add_argument("--repo", default=DEFAULT_REPO,
                              help="OWNER/NAME (по умолчанию %(default)s)")
    refresh_cmd = sub.add_parser(
        "refresh", help="ещё один прогон, если main изменился после прогона этой ночи")
    refresh_cmd.add_argument("--repo", action="append",
                             help=f"OWNER/NAME, можно несколько (по умолчанию {DEFAULT_REPO})")
    args = parser.parse_args(argv)
    def clock():
        return datetime.now(TZ)

    if args.command == "refresh":
        def one(repo):
            try:
                return refresh(clock(), repo, clock=clock)
            except BlockingIOError:
                print(f"refresh {repo}: ночь занята другим запуском, проверю в следующий заход")
                return 0
            except Exception as exc:
                print(f"{repo}: {type(exc).__name__}", file=sys.stderr)
                return 1

        # параллельно: медленный или сломанный проект не съедает окно остальных
        repos = args.repo or [DEFAULT_REPO]
        with ThreadPoolExecutor(max_workers=len(repos)) as pool:
            return max(pool.map(one, repos))
    try:
        result = dispatch(clock(), args.repo, clock=clock)
    except Exception as exc:
        print(f"{args.repo}: {type(exc).__name__}", file=sys.stderr)
        result = 1
    if args.repo == DEFAULT_REPO:
        for repo, jobs in batch_jobs().items():
            try:
                result |= dispatch(clock(), repo, clock=clock, jobs_required=jobs)
            except Exception as exc:
                print(f"{repo}: {type(exc).__name__}", file=sys.stderr)
                result = 1
    return result


if __name__ == "__main__":
    sys.exit(main())
