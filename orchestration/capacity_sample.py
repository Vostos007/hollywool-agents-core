"""Снимок нагрузки хоста для hw-permit (аудит П8/П15): один запуск — одна строка JSON.

hw-permit решает по мгновенному снимку, исторического ряда нагрузки нет: число
тяжёлых исполнителей, которое хост выдерживает, ничем не установлено. Этот скрипт
раз в 5 минут пишет ряд: PSI хоста, доступная память и swap, нагрузка и ядра,
счётчики групп cgroup (orca-worker.service, hw-run-jobs.slice, ci-night-shift,
раннеры CI) с разницей против прошлого снимка, число идущих заданий hw-run,
сколько записей удержания hw-permit видно и сколько сейчас процессов
MCP-помощников с их памятью (по владельцам — только числа и comm предков из
известного списка, без командных строк и окружения). Отчёт по ряду — capacity_report.py.

Числа рядом с null: разница счётчиков известна только для той же группы (по
inode каталога cgroup) и пока счётчики не сбрасывались; задание hw-run живое
только при живом pid с записанным временем старта. hw_permit — сколько
«записей удержания видно» (records_readable), не занятость: безопасный
вид почти всегда incomplete, и читаемая запись может пережить держателя.
Один каталог состояния — один замок: параллельные запуски не пишут
одновременно. Оборванная (не JSON) строка в файле не читается и не ломает
следующий дописывание; целый JSON без перевода строки — строка.

Границы (аудит): только чтение, без побочных эффектов — status hw-permit не
зывается (он чистит мёртвые записи), только `status --safe-json`; командные
строки процессов, окружение и пути с данными в строку не попадают; бюджет — до
1 с CPU. Отсутствующая группа — null, не ошибка: ci-night-shift живёт только
ночью. Хранение — 35 дней, старые файлы удаляет этот же скрипт.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import resource
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # прагматично: python < 3.9
    ZoneInfo = None  # type: ignore[assignment]

PARIS = "Europe/Paris"
UTC = timezone.utc
SCHEMA = 3
KEEP_DAYS = 35
FILE_FMT = "samples-%Y%m%d.jsonl"
FILE_RE = re.compile(r"samples-[0-9]{8}\.jsonl")  # сверяется fullmatch: $ пропускал бы перевод строки
SAMPLE_FILE_LIMIT = 64 * 2**20  # день ряда — около 1 MiB; больше — не файл ряда
LOCK_NAME = ".lock"
LOCK_WAIT_S = 30.0
LOCK_POLL_S = 0.1
EXIT_FAILED = 1
EXIT_LOCKED = 3
SAMPLER = Path(__file__).resolve().parent
PERMIT_SCRIPT = SAMPLER / "hw_permit.py"
PROC = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
READ_LIMIT = 65536
PERMIT_TIMEOUT_S = 5.0

# Юниты по факту хоста 27.11 (systemctl list-units, система и --user): раннеры
# GitHub Actions — системные github-runner{,-2,-3,-4}, github-runner-agents{,-2},
# github-runner-hollywool-ru, github-runner-skills, github-runner-truthsource
# (лежат в system.slice/system-hwci.slice) и пользовательские etsy-api, mods,
# router{,-2,-3,-4} (app.slice); срез заданий плагина; ночная смена; служба агентов Orca.
CI_RUNNERS = ("github-runner.service", "github-runner-2.service", "github-runner-3.service",
              "github-runner-4.service", "github-runner-agents.service", "github-runner-agents-2.service",
              "github-runner-hollywool-ru.service", "github-runner-skills.service",
              "github-runner-truthsource.service", "github-runner-etsy-api.service",
              "github-runner-mods.service", "github-runner-router.service",
              "github-runner-router-2.service", "github-runner-router-3.service",
              "github-runner-router-4.service")
GROUPS = ("orca-worker.service", "hw-run-jobs.slice", "ci-night-shift.service") + CI_RUNNERS
EVENT_KEYS = ("high", "max", "oom", "oom_kill")
CPU_USAGE_KEY = "usage_usec"
CPU_STAT_KEYS = ("usage_usec", "nr_throttled", "throttled_usec")
PSI_RESOURCES = ("cpu", "memory", "io")
PSI_LINES = ("some", "full")
PERMIT_KINDS = ("tests", "lane", "review")
DELTA_FIELDS = (("memory_events_high", "d_memory_events_high"),
                ("memory_events_max", "d_memory_events_max"),
                ("memory_events_oom", "d_memory_events_oom"),
                ("memory_events_oom_kill", "d_memory_events_oom_kill"),
                ("cpu_usage_usec", "d_cpu_usage_usec"),
                ("cpu_nr_throttled", "d_cpu_nr_throttled"),
                ("cpu_throttled_usec", "d_cpu_throttled_usec"))
VMSTAT_KEYS = ("pswpin", "pswpout")
MCP_OWNERS = ("claude", "codex", "pi", "opencode", "agy", "cursor-agent", "grok", "hermes", "orca")  # comm предка-владельца
# поле pid и поле времени старта в status.json задания по состоянию (как пишет hw_run)
JOB_PID_KEYS = {"running": ("pid", "pid_start"), "starting": ("runner_pid", "runner_start")}
JOB_ACTIVE_TTL_S = 7 * 86400  # каталог, где ничего не менялось неделю, не читается
STAT_STARTTIME = 19  # поле starttime в /proc/PID/stat после закрывающей скобки
STAT_STATE = 0  # поле state: Z — зомби


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hw-capacity"


def _user_slice(cgroup_root: Path) -> Path:
    uid = os.getuid()
    return cgroup_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"


def _read(path: Path | str, limit: int = READ_LIMIT, errors: str = "strict", dir_fd: int | None = None) -> str | None:
    """Обычный файл не больше limit байт; всё остальное (нет, каталог, FIFO, битое) — None.

    errors="replace" — для файлов ряда: битый UTF-8 не отменяет чтение целых строк.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except (OSError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)  # FIFO, каталог: дескриптор не держать (иначе обход заданий исчерпает лимит)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors=errors, closefd=True) as handle:
            data = handle.read(limit + 1)
    except (OSError, UnicodeError, ValueError):
        return None
    return data if len(data) <= limit else None


def _read_at(directory_fd: int, name: str) -> str | None:
    """То же, что _read, но файл открывается относительно дескриптора каталога группы."""
    return _read(name, dir_fd=directory_fd)


def _open_dir(directory: Path) -> int | None:
    try:
        return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None


def _dir_inode(directory_fd: int) -> int | None:
    try:
        return os.fstat(directory_fd).st_ino
    except OSError:
        return None


def _int(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        return int(text.strip())
    except ValueError:
        return None


def _kv(text: str | None) -> dict[str, str]:
    return dict(line.split(None, 1) for line in (text or "").splitlines() if len(line.split(None, 1)) == 2)


# --- хост -----------------------------------------------------------------------


def _psi_text(text: str | None) -> dict[str, dict[str, float]] | None:
    lines: dict[str, dict[str, float]] = {}
    for line in (text or "").splitlines():
        fields = line.split()
        if fields and fields[0] in PSI_LINES:
            values = {}
            for field in fields[1:]:
                name, eq, value = field.partition("=")
                if eq and name in ("avg10", "avg60"):
                    try:
                        values[name] = float(value)
                    except ValueError:
                        pass
            lines[fields[0]] = values
    return lines if all(name in lines for name in PSI_LINES) else None


def _psi(proc: Path) -> dict[str, dict[str, dict[str, float]] | None]:
    """PSI хоста: для cpu/memory/io строки some и full, поля avg10 и avg60."""
    return {res: _psi_text(_read(proc / "pressure" / res)) for res in PSI_RESOURCES}


def _vmstat(proc: Path, prev: dict | None) -> dict[str, int | None]:
    """Счётчики swap-in/swap-out из /proc/vmstat и их дельты против прошлого снимка."""
    raw = _kv(_read(proc / "vmstat", limit=262144))
    out: dict[str, int | None] = {k: _int(raw.get(k)) for k in VMSTAT_KEYS}
    prev_vm = prev.get("vmstat") if isinstance(prev, dict) and isinstance(prev.get("vmstat"), dict) else None
    for k in VMSTAT_KEYS:
        old = prev_vm.get(k) if prev_vm else None
        new = out[k]
        out[f"d_{k}"] = (new - old) if (old is not None and new is not None and new >= old) else None
    return out


def _boot_id(proc: Path) -> str | None:
    raw = _read(proc / "sys" / "kernel" / "random" / "boot_id", limit=128)
    val = raw.strip() if raw else ""
    return val if re.fullmatch(r"[0-9a-f-]{8,64}", val) else None


def _meminfo(proc: Path) -> dict[str, int | None]:
    fields = {}
    for line in (_read(proc / "meminfo") or "").splitlines():
        name, sep, rest = line.partition(":")
        if sep and name.strip() in ("MemAvailable", "SwapTotal", "SwapFree"):
            value = _int(rest.split()[0]) if rest.split() else None
            fields[name.strip()] = value
    return {"available_kib": fields.get("MemAvailable"), "swap_total_kib": fields.get("SwapTotal"),
            "swap_free_kib": fields.get("SwapFree")}


def _loadavg(proc: Path) -> list[float] | None:
    parts = (_read(proc / "loadavg") or "").split()
    try:
        return [float(parts[i]) for i in range(3)]
    except (IndexError, ValueError):
        return None


def _mcp_args(argv: list[str]) -> bool:
    """Аргументы процесса-помощника: среди первых 6 есть слово mcp в имени файла
    аргумента (последняя часть пути, без регистра; разделители слова - _ . @
    и края строки: gbrain-mcp, mcp-server-github, mcp_server.py, context7-mcp)
    или аргумент ровно mcp/--mcp (codegraph serve --mcp). Прочие параметры и путь
    после --mcp-config — настройка запускающей программы, не признак помощника."""
    for before, arg in zip([""] + argv, argv[:6]):
        if arg in ("mcp", "--mcp"):
            return True
        if arg.startswith("-") or before == "--mcp-config":
            continue
        if "mcp" in re.split("[-_.@]", arg.rsplit("/", 1)[-1].lower()):
            return True
    return False


def _mcp_memory(status_text: str | None) -> tuple[int, int] | None:
    """(RssAnon, VmSwap) в KiB из /proc/PID/status: только анонимные страницы,
    общие (RssFile, RssShmem) не считаются дважды; RssAnon нет — процесс нечитаем."""
    values: dict[str, int] = {}
    for line in (status_text or "").splitlines():
        name, sep, rest = line.partition(":")
        if sep and name.strip() in ("RssAnon", "VmSwap") and rest.split():
            values[name.strip()] = _int(rest.split()[0]) or 0
    return (values["RssAnon"], values.get("VmSwap", 0)) if "RssAnon" in values else None


def _mcp_owner(parent: int, ppids: dict[int, int], comms: dict[int, str]) -> str:
    """Владелец помощника: comm первого предка из MCP_OWNERS; родитель pid 1 — «orphan»;
    предка из списка нет (цепочка оборвалась или дошла до низа) — «other»."""
    if parent == 1:
        return "orphan"
    pid, seen = parent, set()
    while pid not in seen and pid in comms:
        seen.add(pid)
        if comms[pid] in MCP_OWNERS:
            return comms[pid]
        pid = ppids[pid]
    return "other"


def _mcp_wrapped(pid: int, helpers: dict, ppids: dict[int, int], comms: dict[int, str]) -> bool:
    """Выше по цепочке до владельца есть другой помощник (npx → sh → node)."""
    pid, seen = ppids[pid], set()
    while pid not in seen and pid in comms and comms[pid] not in MCP_OWNERS:
        if pid in helpers:
            return True
        seen.add(pid)
        pid = ppids[pid]
    return False


def _mcp(proc: Path = PROC) -> dict | None:
    """MCP-помощники сейчас: сколько их и памяти (RssAnon + VmSwap), по владельцам.

    Один проход по каталогам-числам /proc: cmdline (первые 6 аргументов — по слову
    mcp), stat (comm и ppid) и для помощников status (память). Обёртка и её
    потомки (npx → sh → node) — один помощник: в count только верхний, память общая. Исчезнувший или нечитаемый процесс пропускается; /proc целиком
    не читается — None. В замер идут только числа и comm предков из списка —
    никаких аргументов и путей. Функция не бросает исключений.
    """
    try:
        names = [entry.name for entry in os.scandir(proc) if entry.name.isdigit()]
    except OSError:
        return None
    ppids: dict[int, int] = {}
    comms: dict[int, str] = {}
    helpers: dict[int, tuple[int, int]] = {}  # pid → (RssAnon, VmSwap), KiB
    for name in names:
        pid = int(name)
        argv_text = _read(proc / name / "cmdline", errors="replace")
        stat_text = _read(proc / name / "stat", errors="replace")
        if argv_text is None or stat_text is None:
            continue
        open_i, close_i = stat_text.find("("), stat_text.rfind(")")
        fields = stat_text[close_i + 1:].split() if close_i >= 0 else []
        try:
            ppid = int(fields[1])
        except (IndexError, ValueError):
            continue
        if open_i < 0 or close_i < open_i:
            continue
        argv, comm = argv_text.split("\0"), stat_text[open_i + 1:close_i]
        program = argv[0].rsplit("/", 1)[-1]  # comm у Claude Code бывает номером версии
        ppids[pid], comms[pid] = ppid, program if program in MCP_OWNERS else comm
        if comms[pid] not in MCP_OWNERS and _mcp_args(argv):
            memory = _mcp_memory(_read(proc / name / "status", errors="replace"))
            if memory is not None:
                helpers[pid] = memory
    owners: dict[str, int] = {}
    for pid in helpers:
        if not _mcp_wrapped(pid, helpers, ppids, comms):  # потомок обёртки: память учтена, count — нет
            owner = _mcp_owner(ppids[pid], ppids, comms)
            owners[owner] = owners.get(owner, 0) + 1
    return {"count": sum(owners.values()), "rss_anon_kib": sum(m[0] for m in helpers.values()),
            "swap_kib": sum(m[1] for m in helpers.values()),
            "by_owner": {owner: owners[owner] for owner in sorted(owners)}}


# --- группы cgroup --------------------------------------------------------------


def _group_dir(name: str, cgroup_root: Path, user_slice: Path) -> Path | None:
    """Каталог группы: system.slice (и её вложенные срезы — system-hwci.slice и подобные),
    app.slice и background.slice пользователя; срезы hw-run — в hw.slice/hw-run.slice."""
    system = cgroup_root / "system.slice"
    try:
        nested = sorted(entry.name for entry in os.scandir(system) if entry.name.endswith(".slice"))
    except OSError:
        nested = []
    candidates = [system / name, user_slice / "app.slice" / name, user_slice / "background.slice" / name]
    candidates += [system / sub / name for sub in nested]
    if name.endswith(".slice"):
        candidates.append(user_slice / "hw.slice" / "hw-run.slice" / name)
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _inode(directory: Path) -> int | None:
    """Кто сейчас по этому имени (без перехода по ссылке)."""
    try:
        return os.stat(directory, follow_symlinks=False).st_ino
    except OSError:
        return None


def _deltas(current: dict, before: dict | None) -> dict[str, int | None]:
    """Прирост счётчиков группы против прошлого снимка.

    Считать можно только ту же группу: пересозданная по тому же пути начинает
    счётчики с нуля, поэтому inode прошлого каталога должен совпасть, и ни один
    счётчик не должен уменьшиться. Иначе вся группа — null, а не выдуманная разница.
    """
    out = {delta: None for _, delta in DELTA_FIELDS}
    if not isinstance(before, dict) or before.get("inode") is None or before["inode"] != current.get("inode"):
        return out
    pairs = [(before.get(field), current.get(field), delta) for field, delta in DELTA_FIELDS]
    if any(old is not None and new is not None and new < old for old, new, _ in pairs):
        return out
    for old, new, delta in pairs:
        out[delta] = new - old if old is not None and new is not None else None
    return out


def _read_cgroup_dir(directory: Path, before: dict | None) -> dict | None:
    fd = _open_dir(directory)
    if fd is None:  # исчез или заменён не каталогом между поиском и открытием
        return None
    try:
        inode = _dir_inode(fd)
        read = lambda filename: _read_at(fd, filename)
        events = {key: _int(value) for key, value in _kv(read("memory.events")).items() if key in EVENT_KEYS}
        high, limit = read("memory.high"), read("memory.max")
        cpu_kv = _kv(read("cpu.stat"))
        current = read("memory.current")
        cg_psi = {
            "cpu": _psi_text(read("cpu.pressure")),
            "memory": _psi_text(read("memory.pressure")),
        }
        # значения прочтены из одного каталога (дескриптор); если по имени сейчас другой
        # каталог, группу пересоздали или подменили во время чтения — разниц нет
        moved = _dir_inode(fd) != inode or _inode(directory) != inode
    finally:
        os.close(fd)
    out: dict = {
        "present": True,
        "inode": inode,
        "memory_current": _int(current),
        "memory_high": None if high is None or high.strip() == "max" else _int(high),
        "memory_max": None if limit is None or limit.strip() == "max" else _int(limit),
        "cpu_usage_usec": _int(cpu_kv.get(CPU_USAGE_KEY)),
        "cpu_nr_throttled": _int(cpu_kv.get("nr_throttled")),
        "cpu_throttled_usec": _int(cpu_kv.get("throttled_usec")),
        "psi": cg_psi,
    }
    for key in EVENT_KEYS:
        out[f"memory_events_{key}"] = events.get(key)
    out.update(_deltas(out, before if not moved else None))
    return out


def _group(name: str, cgroup_root: Path, user_slice: Path, prev: dict | None) -> dict | None:
    """Счётчики группы; None — группы нет (ci-night-shift днём, раннер не запущен)."""
    directory = _group_dir(name, cgroup_root, user_slice)
    if directory is None:
        return None
    before = (prev or {}).get("groups", {}).get(name) if isinstance(prev, dict) else None
    return _read_cgroup_dir(directory, before)


def _ancestors(cgroup_root: Path, user_slice: Path, prev: dict | None) -> dict[str, dict | None]:
    """Снимок родительского user-<uid>.slice (предок hw-run-jobs.slice и сеансов)."""
    parent = user_slice.parent
    before = (prev or {}).get("ancestors", {}).get("user_slice") if isinstance(prev, dict) else None
    return {"user_slice": _read_cgroup_dir(parent, before) if parent.is_dir() else None}


# --- задания hw-run и слоты hw-permit -------------------------------------------


def _jobs_root() -> Path:
    """Каталог заданий hw-run — как jobs_root() в hw_run: HW_RUN_JOBS, иначе $XDG_STATE_HOME/hw-run/jobs."""
    return Path(os.environ.get("HW_RUN_JOBS")
                or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hw-run" / "jobs")


def _stat_fields(proc: Path, pid: int) -> list[bytes] | None:
    """Поля /proc/PID/stat после закрывающей скобки: state — первое, starttime — поле 22."""
    try:
        return (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
    except OSError:
        return None


def _start_ticks(proc: Path, pid: int) -> int | None:
    """Время старта процесса в тиках с загрузки (/proc/PID/stat, поле 22) — идентификатор pid при повторном использовании."""
    fields = _stat_fields(proc, pid)
    if fields is None:
        return None
    try:
        return int(fields[STAT_STARTTIME]) if len(fields) > STAT_STARTTIME else None
    except ValueError:
        return None


def _process_alive(proc: Path, pid: object, expected_start: object) -> bool:
    """Живой pid с тем же временем старта, что в записи (как pid_alive в hw_run: зомби — не живой)."""
    if type(pid) is not int or pid <= 0 or type(expected_start) is not int:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OverflowError:
        return False
    fields = _stat_fields(proc, pid)
    if fields is None or fields[STAT_STATE:STAT_STATE + 1] == [b"Z"]:
        return False
    try:
        return len(fields) > STAT_STARTTIME and int(fields[STAT_STARTTIME]) == expected_start
    except ValueError:
        return False


def _hw_run_detailed(jobs_root: Path, cgroup_root: Path, user_slice: Path, proc: Path = PROC,
                     now: datetime | None = None, ttl_s: float = JOB_ACTIVE_TTL_S) -> tuple[dict, dict]:
    """Идущие задания — по status.json, без argv; раздельно running и starting."""
    running_only = starting_only = unreadable = stale = 0
    cutoff = (now or datetime.now(UTC)).timestamp() - ttl_s
    try:
        entries = list(os.scandir(jobs_root))
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.startswith("job-"):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                stale += 1
                continue
        except OSError:
            continue
        text = _read(Path(entry.path) / "status.json")
        if text is None:  # нет status.json — готовящееся или убранное задание, не ошибка
            continue
        try:
            status = json.loads(text)
        except (ValueError, RecursionError):
            status = None
        if not isinstance(status, dict):
            unreadable += 1
            continue
        state = status.get("state")
        if not isinstance(state, str):  # не-строка — нечитаемая запись, а не «не идёт» или исключение
            unreadable += 1
            continue
        pid_key, start_key = JOB_PID_KEYS.get(state, (None, None))
        if pid_key is not None and _process_alive(proc, status.get(pid_key), status.get(start_key)):
            if state == "running":
                running_only += 1
            else:
                starting_only += 1
    jobs_slice = _group_dir("hw-run-jobs.slice", cgroup_root, user_slice)
    try:
        scopes = sum(1 for entry in os.scandir(jobs_slice) if entry.name.startswith("hw-run-") and entry.name.endswith(".scope")) if jobs_slice else 0
    except OSError:
        scopes = 0
    summary = {"jobs_running": running_only + starting_only, "jobs_unreadable": unreadable,
               "scopes": scopes, "jobs_stale": stale}
    detail = {"running": running_only, "starting": starting_only}
    return summary, detail


def _hw_run(jobs_root: Path, cgroup_root: Path, user_slice: Path, proc: Path = PROC,
            now: datetime | None = None, ttl_s: float = JOB_ACTIVE_TTL_S) -> dict:
    summary, _ = _hw_run_detailed(jobs_root, cgroup_root, user_slice, proc, now, ttl_s)
    return summary


def _permit_kind(report: object) -> dict:
    """Одного вида слотов — сколько записей удержания видно hw-permit, не занятость.

    records_readable — число записей с record_state readable, если список
    held разобрался, иначе null с reason. Сколько слотов держат, ряд не знает:
    вид safe-json почти всегда incomplete (отсутствие записи не доказывает
    свободный слот), и читаемая запись может пережить держателя.
    incomplete — флаг как есть (true, false, null, если его нет или он не bool);
    reason — только для неразбираемого ответа (нет вида, список не разобрался).
    """
    if not isinstance(report, dict):
        return {"records_readable": None, "incomplete": None, "reason": "missing"}
    held = report.get("held")
    parsed = isinstance(held, list) and all(isinstance(record, dict) for record in held)
    flag = report.get("incomplete")
    return {"records_readable": sum(1 for record in held if record.get("record_state") == "readable") if parsed else None,
            "incomplete": flag if type(flag) is bool else None,
            "reason": None if parsed else "unreadable"}


def _hw_permit_detailed(permit_script: Path | None = None,
                        timeout_s: float = PERMIT_TIMEOUT_S) -> tuple[dict | None, int | None]:
    """По видам слотов — записей удержания видно, плюс число подтверждённо живых ждущих.

    Обычный status чистит мёртвые записи и ждущих — это побочный эффект, здесь
    запрещённый. (None, None) — скрипт не ответил за timeout_s или ответил не тем.
    """
    script = permit_script or PERMIT_SCRIPT
    if not script.is_file():
        return None, None
    try:
        done = subprocess.run([sys.executable, str(script), "status", "--safe-json"],
                              capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, None
    try:
        data = json.loads(done.stdout) if done.returncode == 0 else None
        kinds = data["kinds"]
        out = {kind: _permit_kind(kinds.get(kind)) for kind in PERMIT_KINDS}
        out["waiting"] = sum(len(report["waiting"]) for report in kinds.values()
                             if isinstance(report, dict) and isinstance(report.get("waiting"), list))
        waiting_alive = sum(
            1
            for report in kinds.values()
            if isinstance(report, dict) and isinstance(report.get("waiting"), list)
            for item in report["waiting"]
            if isinstance(item, dict) and item.get("process_state") == "alive"
        )
    except (TypeError, KeyError, AttributeError, ValueError):
        return None, None
    return out, waiting_alive


def _hw_permit(permit_script: Path | None = None, timeout_s: float = PERMIT_TIMEOUT_S) -> dict | None:
    """По видам слотов — записей удержания видно, из `hw-permit status --safe-json` (только чтение).

    Обычный status чистит мёртвые записи и ждущих — это побочный эффект, здесь
    запрещённый. None — скрипт не ответил за timeout_s или ответил не тем.
    """
    return _hw_permit_detailed(permit_script, timeout_s)[0]


def _cpu_seconds() -> float:
    """Процессорное время запуска целиком: сам сэмплер плюс дожданные дочерние процессы (hw-permit)."""
    own, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return sum((own.ru_utime, own.ru_stime, children.ru_utime, children.ru_stime))


# --- сборка строки --------------------------------------------------------------


def take_sample(proc: Path = PROC, cgroup_root: Path = CGROUP_ROOT, user_slice: Path | None = None,
                jobs_root: Path | None = None, permit_script: Path | None = None,
                now: datetime | None = None, prev: dict | None = None, nproc: int | None = None,
                permit_timeout_s: float = PERMIT_TIMEOUT_S) -> dict:
    started = _cpu_seconds()
    now = now or datetime.now(UTC)
    user_slice = user_slice or _user_slice(cgroup_root)
    try:
        paris = now.astimezone(ZoneInfo(PARIS)) if ZoneInfo else None
    except (KeyError, ValueError):  # нет базы tzdata — честный null вместо выдуманного смещения
        paris = None
    hw_run_summary, jobs_detail = _hw_run_detailed(
        jobs_root if jobs_root is not None else _jobs_root(), cgroup_root, user_slice, proc, now
    )
    hw_permit_summary, permit_waiting_alive = _hw_permit_detailed(permit_script, permit_timeout_s)
    sample = {
        "schema": SCHEMA,
        "ts_utc": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ts_paris": paris.isoformat(timespec="seconds") if paris else None,
        "paris_hour": paris.hour if paris else None,
        "boot_id": _boot_id(proc),
        "psi": _psi(proc),
        "mem": _meminfo(proc),
        "vmstat": _vmstat(proc, prev),
        "loadavg": _loadavg(proc),
        "nproc": nproc if nproc is not None else os.cpu_count(),
        "mcp": _mcp(proc),
        "groups": {name: _group(name, cgroup_root, user_slice, prev) for name in GROUPS},
        "ancestors": _ancestors(cgroup_root, user_slice, prev),
        "hw_run": hw_run_summary,
        "jobs_detail": jobs_detail,
        "hw_permit": hw_permit_summary,
        "permit_waiting_alive": permit_waiting_alive,
    }
    sample["cpu_sec"] = round(_cpu_seconds() - started, 3)
    return sample


# --- хранение -------------------------------------------------------------------


def _file(state_dir: Path, day: datetime) -> Path:
    return state_dir / day.astimezone(UTC).strftime(FILE_FMT)


def _whole_lines(text: str) -> list[str]:
    """Строки, законченные переводом строки, плюс хвост без перевода — он может оказаться
    целым JSON (дописывание оборвалось на последнем байте): решает _last_sample."""
    return text.split("\n")[:-1] if text.endswith("\n") else text.split("\n")


def _last_sample(text: str) -> dict | None:
    """Последняя целая строка файла: битый UTF-8 (U+FFFD после replace) и не-JSON пропускаются.

    Целый JSON без перевода строки — тоже целая строка: следующая разница
    считается от неё, и интервал не попадает в отчёт дважды.
    """
    for line in reversed(_whole_lines(text)):
        if not line or "\ufffd" in line:
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if _usable_base(data):
            return data
    return None


def _usable_base(data: object) -> bool:
    """База разниц — только снимок, который примет и отчёт: словарь со строкой ts_utc;
    groups, если есть, — словарь. Иначе ({} или groups не словарь) берётся строка раньше."""
    return (isinstance(data, dict) and _parses_like_report(data.get("ts_utc"))
            and isinstance(data.get("groups", {}), dict))


def _parses_like_report(value: object) -> bool:
    """Та же проверка времени, что _parse_ts в capacity_report: строка ISO 8601, Z = UTC."""
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return True


def previous_sample(state_dir: Path, now: datetime) -> dict | None:
    """Последняя целая строка сегодняшнего (затем вчерашнего) файла; нет — None.

    Оборванная (не JSON) запись не читается и не мешает: файл читается с
    заменой битых байтов. Целый JSON без перевода строки — строка.
    """
    for days_ago in (0, 1):
        text = _read(_file(state_dir, now - timedelta(days=days_ago)), SAMPLE_FILE_LIMIT, errors="replace")
        if text is None:
            continue
        data = _last_sample(text)
        if data is not None:
            return data
    return None


def _write_once(fd: int, data: bytes) -> None:
    """Одним os.write; неполная запись — ошибка, а не «допишем в следующий раз»."""
    written = os.write(fd, data)
    if written != len(data):
        raise OSError(f"дозапись оборвалась: {written} из {len(data)} байт")


def append_sample(sample: dict, state_dir: Path, now: datetime | None = None) -> Path:
    """Одна строка одним os.write с переводом строки (O_APPEND).

    Файл без перевода строки в конце сначала получает перевод строки: целый
    JSON-хвост становится строкой ряда, битый остаётся как есть и отчёт его
    пропускает; в обоих случаях разницы новой строки считаны от последней
    целой строки (previous_sample), так что интервал не учитывается дважды.
    """
    path = _file(state_dir, now or datetime.now(UTC))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = (json.dumps(sample, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):  # FIFO с именем ряда: запись ушла бы в никуда с кодом 0
            raise OSError(f"файл ряда не обычный: {path}")
        size = info.st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            _write_once(fd, b"\n")
        _write_once(fd, payload)
    finally:
        os.close(fd)
    return path


class StateLock:
    """Эксклюзивная блокировка каталога состояния: flock на файле-замке в нём.

    Чтение прошлого снимка, сбор и дописывание идут под одним замком: второй
    запуск ждёт не дольше wait_s и уходит без записи, вместо второй строки с
    той же разницей против прошлого снимка. Закрытие дескриптора снимает замок,
    в том числе когда процесс упал.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, wait_s: float = LOCK_WAIT_S) -> bool:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(min(LOCK_POLL_S, max(0.0, deadline - time.monotonic())))

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> StateLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def rotate(state_dir: Path, now: datetime | None = None, keep_days: int = KEEP_DAYS) -> list[str]:
    """Удаляет обычные файлы снимков старше keep_days (сегодняшний — первый день).

    Только обычный файл с точным именем samples-YYYYMMDD.jsonl (fullmatch, без
    $ перед переводом строки) с настоящей датой: ссылки, FIFO и прочее с таким
    именем не трогаются. Вне цикла — молча.
    """
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    removed = []
    try:
        entries = sorted(os.scandir(state_dir), key=lambda entry: entry.name)
    except OSError:
        return removed
    for entry in entries:
        if not FILE_RE.fullmatch(entry.name):
            continue
        try:
            info = os.lstat(entry.path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            day = datetime.strptime(entry.name[8:16], "%Y%m%d").date()
        except ValueError:  # samples-20260230.jsonl — не файл ряда, оставляем
            continue
        if (today - day).days >= keep_days:
            try:
                os.unlink(entry.path)
            except OSError:
                continue
            removed.append(entry.name)
    return removed


def main(argv: list[str] | None = None, now: datetime | None = None, **paths) -> int:
    parser = argparse.ArgumentParser(description="Один снимок нагрузки хоста — одна строка JSON.")
    parser.add_argument("--state-dir", default=str(_state_dir()), help="куда писать (по умолчанию $XDG_STATE_HOME/hw-capacity)")
    parser.add_argument("--lock-wait", type=float, default=LOCK_WAIT_S,
                        help="сколько секунд ждать замок каталога состояния, занятый другим снимком")
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir)
    try:
        with StateLock(state_dir / LOCK_NAME) as lock:
            if not lock.acquire(args.lock_wait):
                print(f"hw-capacity: замок занят другим снимком, ждал {args.lock_wait:g} с — выхожу без записи",
                      file=sys.stderr)
                return EXIT_LOCKED
            now = now or datetime.now(UTC)  # метка — после ожидания замка, а не до
            prev = previous_sample(state_dir, now)
            sample = take_sample(now=now, prev=prev, **paths)
            path = append_sample(sample, state_dir, now)
            rotate(state_dir, now)
    except OSError as exc:
        print(f"hw-capacity: снять снимок не вышло: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
