"""Пропуск на тяжёлую работу (наряд hw-permit).

Каждый тяжёлый процесс (набор pytest, панель агента) занимает слот своего
вида: файл с `fcntl.flock` (как project_lock в state_paths.py) и JSON-записью держателя рядом со слотом. Кроме слота старт
ждёт ресурсов: MemAvailable >= порога и нагрузка за 1 минуту <= удвоенного
числа ядер. Ожидание без ограничения по времени: процесс не получает отказа
и не теряется. Упавший или убитый держатель освобождает flock ядром, его
мёртвая запись игнорируется и чистится при первом же чтении.

Числа слотов — в одном месте (SLOTS) и переопределяются окружением:
HW_PERMIT_SLOTS_TESTS / HW_PERMIT_SLOTS_LANES / HW_PERMIT_SLOTS_REVIEW, каталог — HW_PERMIT_DIR.

Наряд svyaz-board-automerge: ожидание осталось умолчанием (бесконечно),
но acquire()/cmd_run()/CLI принимают timeout_s/--timeout — по истечении
PermitTimeout с человекочитаемым диагнозом, кто держит слот. Полный набор
репозитория (.github/checks/run_tests.py) идёт под видом tests и берёт любой
свободный слот вида. Лимит на репозиторий задаёт HW_PERMIT_REPO_LIMIT
(по умолчанию 2); держатели того же GITHUB_RUN_ID не считаются.
Репозиторий в записи необязателен, без него лимит не
применяется (решение владельца 26.09 уточнено задачей 04.11).

Аварийный проход `run --kind tests --urgent --max-runtime N` встаёт первым
на обычный слот и учитывает HW_PERMIT_URGENT_RESERVE_MB; срок обязателен и по истечении гасит дерево
тем же завершением, что и отмена. Запись ждущего несёт priority=ci и urgent=true,
запись держателя urgent=true: старый код читает их как обычные. Приоритет
действует между новыми версиями: в окне смешения старый CI или локальный код
может пройти раньше ждущего urgent. Копия у раннеров обновляется службой уборки
до 5 минут после слияния; PR hollywool-agents может работать на старой базе.
Порядок тогда хуже, но общий бюджет сохранён. Включать HW_PERMIT_URGENT в
workflow можно только после совпадения копии с main.

Наряд lane-slot-reserve (владелец 07.10): слот полосы проверяется и
резервируется ДО подъёма полосы. Резерв — файл reservations/<token>.json
{kind, owner, pid, slot, expires} рядом с состоянием; слот под него
выбирается и пишется под flock самого слота — той же сериализацией, что
очередь и счёт свободных, без новой точки. Живой резерв зажимает свой слот:
без токена run видит его занятым, run --claim <token> берёт его в обход
очереди и гасит резерв. Мёртвый (истёкший по TTL или оставшийся от
умершего процесса) резерв чистится при первом чтении.

Лист cgroup на прогон (run_result с собственным слотом): ядро держит полный список
процессов, cgroup.kill гасит всех, `populated 0` в cgroup.events доказывает пустоту.
Рамка (решение владельца): доказательство рассчитано на кооперативные процессы.
Процесс того же uid, который нарочно переселяется в чужой или соседний cgroup, вне
рамки: он и так может убить или сломать что угодно своего пользователя, очередь
тестов от него не защита.
"""

from __future__ import annotations

import argparse
import calendar
import fcntl
import json
import math
import os
import pwd
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

def _host_home() -> Path:
    """Дом учётной записи для общего состояния хоста — не `$HOME`.

    CI подменяет HOME на runner.temp (ci.yml, env шага тестов), и лок семафора
    уезжал бы во временный каталог раннера — параллельные прогоны перестали бы
    видеть друг друга. Учётная запись на хосте одна у local-гейтов и раннеров,
    поэтому её passwd-дом и есть host-global (тред PR #229, P1).
    """
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:  # uid без записи в passwd — прежнее поведение
        return Path.home()


SLOT_DIR = Path(os.environ.get("HW_PERMIT_DIR")
                or _host_home() / ".local" / "state" / "hw-permit")
# review — квота проверяющих (панели sol/agy/terra/astra), отдельно от воркеров (lane).
KINDS = ("tests", "lane", "review")
SLOTS = {
    "tests": int(os.environ.get("HW_PERMIT_SLOTS_TESTS", "3")),
    "lane": int(os.environ.get("HW_PERMIT_SLOTS_LANES", "18")),  # владелец 09.10: 12→16; 19.10: 16→18 под квоту review
    "review": int(os.environ.get("HW_PERMIT_SLOTS_REVIEW", "6")),  # владелец 19.10: панели проверяющих отдельной квотой
}
# Виды, у которых CI-job берёт любой свободный слот, а лимит репозитория
# считается по полям repo/run записи. Прежняя константа CI_JOB_SLOTS (слот 0)
# убрана: её читал только прежний run_tests.py из того же checkout, а он заменён вместе с модулем.
REPO_LIMITED_KINDS = ("tests",)
_REPO_LIMIT_RAW = os.environ.get("HW_PERMIT_REPO_LIMIT", "")
REPO_LIMIT = int(_REPO_LIMIT_RAW) if re.fullmatch(r"[0-9]{1,7}", _REPO_LIMIT_RAW) and int(_REPO_LIMIT_RAW) >= 1 else 2
# Полный owner/repo из безопасных символов: владелец как на GitHub (буквы, цифры,
# дефис; без точек, значит без «..»), имя — не одни точки. Общая для краткой строки
# «жду слот» (_slot_holders_brief) и сверки держателей с GitHub (status --github-check).
_REPO_OWNER_NAME_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/((?=[^/]*[A-Za-z0-9])[A-Za-z0-9._-]+)")
# Потолок держателя слота tests без своего срока (12.12.2026: отменённый GitHub прогон shopware
# пережил гашение дерева раннером и держал слот 6,6 ч, ночной набор не дождался места).
# Выше любого срока задания (shopware 70 мин, ночной шард 90 мин, замер ≤ 75 мин). Явный
# max_runtime_s (CLI --max-runtime) потолок не трогает. HW_PERMIT_TESTS_MAX_RUNTIME — целые секунды
# от 1 до 9 999 999; иное значение (пусто, 0, дробь, больше семи цифр) — умолчание 3 ч.
_TESTS_RUNTIME_RAW = os.environ.get("HW_PERMIT_TESTS_MAX_RUNTIME", "")
TESTS_MAX_RUNTIME_S = (int(_TESTS_RUNTIME_RAW) if re.fullmatch(r"[0-9]{1,7}", _TESTS_RUNTIME_RAW)
                       and int(_TESTS_RUNTIME_RAW) >= 1 else 3 * 3600)


def _urgent_of(data: dict) -> bool:
    return data.get("urgent") is True
MIN_AVAILABLE_MB = int(os.environ.get("HW_PERMIT_MIN_MEM_MB", "3072"))
# Подложная cgroup-иерархия для тестов (наряд mem-reaper п.2): как LANE_CGROUP_ROOT.
CGROUP_ROOT = Path(os.environ.get("HW_PERMIT_CGROUP_ROOT", "/sys/fs/cgroup"))
PROC_CGROUP = Path(os.environ.get("HW_PERMIT_PROC_CGROUP", "/proc/self/cgroup"))
# Флаг HW_PERMIT_OWN_CGROUP сверяется со штатной принадлежностью, не с подменяемой
# HW_PERMIT_PROC_CGROUP (ревью Codex 26.11): процесс под worker флагом его не снимет.
REAL_PROC_CGROUP = Path("/proc/self/cgroup")
WORKER_UNIT = "/system.slice/orca-worker.service"


def _really_outside_worker() -> bool:
    try:
        lines = REAL_PROC_CGROUP.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    paths = [line.split(":", 2)[2] for line in lines if line.startswith("0::")]
    return len(paths) == 1 and not (paths[0] == WORKER_UNIT or paths[0].startswith(WORKER_UNIT + "/"))


# Включает только ночной запуск тестов (tools/hw-run/hw_night_tests.py): чистый файловый кэш
# группы не считать занятым, как у тестов CI (#757). 01.01.2027 цикл час ждал память: кэша 28 ГиБ, anon 3,5 ГиБ.
NIGHT_CACHE_FREE = False
MOUNTINFO = Path(os.environ.get("HW_PERMIT_MOUNTINFO", "/proc/self/mountinfo"))
MAX_LOAD_PER_CORE = float(os.environ.get("HW_PERMIT_MAX_LOAD_PER_CORE", "2"))
# 07.10 (дефект в DEFECTS.md): дневная волна полос держит load 30–57 при
# потолке 2×ядер — обязательный CI стоял часами. CI-ждущему отдельный потолок;
# память гейтит обоих одинаково.
CI_MAX_LOAD_PER_CORE = float(os.environ.get("HW_PERMIT_CI_MAX_LOAD_PER_CORE", "6"))
# 23.10 (дефект в DEFECTS.md): эмбеддинги ollama на 8 ядрах втрое замедляли
# Orca при load1 ниже потолка. PSI orca-worker cgroup (some avg60) видно голод
# раньше load1; порог с запасом: тихо ≈ 5–7, голод ≈ 20.
MAX_CPU_PSI = float(os.environ.get("HW_PERMIT_MAX_CPU_PSI", "15"))
# 11.11 (решение владельца): замер orca-worker cpu.pressure some avg60=23,35 —
# тесты агентов стояли часами. Отдельный порог только для вида tests;
# виды lane и review остаются на MAX_CPU_PSI.
TESTS_MAX_CPU_PSI = float(os.environ.get("HW_PERMIT_TESTS_MAX_CPU_PSI", "25"))
# Opt in per reviewed deployment: unmanaged CI hosts may have no Orca cgroup.
REQUIRE_CPU_PSI = os.environ.get("HW_PERMIT_REQUIRE_CPU_PSI", "0") == "1"
# Host-wide full memory stall percentage over the last minute.
PROC_PRESSURE_MEMORY = Path("/proc/pressure/memory")
TESTS_MAX_HOST_MEM_PSI = 20.0
# Б2 (04.11): PSI ввода-вывода (some avg60) службы orca-worker для вида tests. Порог
# задаётся только по измерению; 0 (умолчание) — не проверять. Неизвестное значение
# порог не включает и параллельность не поднимает: оно просто ничего не решает.
MAX_IO_PSI = float(os.environ.get("HW_PERMIT_MAX_IO_PSI", "0"))
ANNOUNCE_SEC = float(os.environ.get("HW_PERMIT_ANNOUNCE_SEC", "60"))
# Запас памяти urgent учитывается в обычном поле reserved_mb его слота.
_URGENT_RAW = os.environ.get("HW_PERMIT_URGENT_RESERVE_MB", "")
URGENT_RESERVE_MB = int(_URGENT_RAW) if re.fullmatch(r"[0-9]{1,7}", _URGENT_RAW) else 0

def _my_priority() -> str:
    """Приоритет в очереди (наряд mem-reaper п.13): CI впереди локальных.

    CI — процесс раннера GitHub (GITHUB_ACTIONS=true) или явный
    HW_PERMIT_PRIORITY=ci; остальные — local.
    """
    if (
        os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
        or os.environ.get("HW_PERMIT_PRIORITY", "").lower() == "ci"
    ):
        return "ci"
    return "local"

# Экран ожидания пропуска (наряд permit-one-slot): одна строка-признак на оба
# случая ожидания, печатаемых здесь («жду слот …») и гейтом памяти запуска
# («жду память …»).
WAIT_LINE_RE = re.compile(r"жду (?:слот|память)")


# --- Ресурсы ------------------------------------------------------------------


def _meminfo_fields(path: Path = Path("/proc/meminfo")) -> dict[str, int]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    fields: dict[str, int] = {}
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        try:
            fields[name.strip()] = int(rest.strip().split()[0])
        except (IndexError, ValueError):
            continue
    return fields


def _worker_service_dir() -> Path | None:
    """Каталог cgroup orca-worker.service; None — не нашли.

    Основной путь — по /proc/self/cgroup (процессы внутри службы). Панель в
    app.slice/orca-daemon-*.scope (Orca 1.4.219) в службу не
    входит — тогда берём каноническое место CGROUP_ROOT/system.slice/
    orca-worker.service, когда оно существует (P1-тред codex: без фолбэка
    гейты PSI и запаса памяти не видели службу). Нет и его — None.
    """
    try:
        text = _read_small(PROC_CGROUP)
    except (OSError, UnicodeError):
        text = ""
    for line in text.splitlines():
        parts = line.split(":")
        if len(parts) != 3:
            continue
        path = parts[2].strip("/").split("/")
        if "orca-worker.service" in path:
            relative = path[: path.index("orca-worker.service") + 1]
            return CGROUP_ROOT.joinpath(*relative)
    fallback = CGROUP_ROOT / "system.slice" / "orca-worker.service"
    return fallback if fallback.is_dir() else None


def _read_small(path: Path, limit: int = 4096) -> str:
    """Факт cgroup/proc: без ссылки на конце, без FIFO, только обычный файл, не больше limit."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError(f"{path.name}: not a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{path.name}: too large")
    return data.decode("utf-8")


def _mount_unescape(field: str) -> str:
    """mountinfo пишет пробел, таб, перевод строки и «\\» восьмеричными escape: \\040 и т.п."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mount_hides_ancestors(root: Path) -> bool:
    """Предки скрыты: cgroup2 смонтирован не с корня (namespace/подмонтирование),
    или для точки монтирования нет записи — полноту иерархии не доказать.

    Подложная иерархия тестов (HW_PERMIT_CGROUP_ROOT) проверяется, только если
    задан и HW_PERMIT_MOUNTINFO: подменить корень env можно было и раньше.
    """
    if "HW_PERMIT_CGROUP_ROOT" in os.environ and "HW_PERMIT_MOUNTINFO" not in os.environ \
            and MOUNTINFO == Path("/proc/self/mountinfo"):
        return False
    for line in _read_small(MOUNTINFO, 1 << 20).splitlines():
        fields = line.split()
        if "-" not in fields:
            continue
        sep = fields.index("-")
        if sep + 1 < len(fields) and fields[sep + 1] == "cgroup2" and len(fields) > 4 \
                and Path(_mount_unescape(fields[4])) == root:
            return _mount_unescape(fields[3]) != "/"
    return True  # записи нет — считаем предков скрытыми


class MemoryGroup(NamedTuple):
    path: Path
    limit: int
    current: int

    def headroom(self) -> tuple[int, int]:
        mib = 1024**2
        return (max(0, self.limit - self.current) // mib,
                min(MIN_AVAILABLE_MB, max(self.limit // mib // 2, 1)))


def _memory_capacity(kind: str | None = None) -> tuple[int | None, str | None, list[MemoryGroup]]:
    """Tightest measured high/max headroom of the caller and shared worker.

    Missing/invalid facts are unknown, not unlimited capacity. The cgroup root
    normally has no memory limit files. Exposed root limits may hide ancestors:
    measure them, but defer new work until full ancestry is visible.
    Host MemAvailable remains a separate bound. Returns the tightest headroom
    plus per-group facts: a group's need is half of its own
    limit capped by MIN_AVAILABLE_MB (владелец 29.10: CI-служба с потолком
    2 ГиБ не наберёт 3 ГиБ запаса), но не ноль — группа на нулевом потолке
    работу не примет.

    CI вне orca-worker живёт в своей ограниченной группе: забитый общий worker
    — забота агентов, его запас CI не меряет; хост — общий предел (MemAvailable).
    """
    try:
        root = CGROUP_ROOT.resolve(strict=True)
        membership = [line.split(":", 2)[2]
                      for line in _read_small(PROC_CGROUP).splitlines()
                      if line.startswith("0::")]
        if len(membership) != 1:
            return None, "membership missing or ambiguous", []
        raw = membership[0]
        parts = raw[1:].split("/") if raw != "/" else []
        if not raw.startswith("/") or any(p in ("", ".", "..") for p in parts):
            return None, "membership invalid", []
        leaf = root.joinpath(*parts)
        if leaf.resolve(strict=True) != leaf:
            return None, "membership symlink", []
        if not leaf.is_dir():
            return None, "membership is not a directory", []
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return None, "membership unreadable", []
    try:
        if _mount_hides_ancestors(root):
            return None, "cgroup mount hides ancestors", []
    except (OSError, UnicodeError):
        return None, "mountinfo unreadable", []

    groups = set()
    def ancestors(path):
        while True:
            groups.add(path)
            if path == root:
                break
            path = path.parent

    ancestors(leaf)
    worker = root / "system.slice" / "orca-worker.service"
    # CI вне worker его не меряет; лист под worker и так несёт его в цепочке.
    # HW_PERMIT_OWN_CGROUP=1 — служба в своей группе вне worker (ночная смена):
    # снимает только замер чужого worker, приоритет и проверки CPU/I/O — как у local.
    own_group = os.environ.get("HW_PERMIT_OWN_CGROUP", "") == "1" and _really_outside_worker()
    skip_worker = (_my_priority() == "ci" or own_group) and worker not in (leaf, *leaf.parents)
    try:
        worker.stat()
    except FileNotFoundError:
        pass  # Unmanaged callers are still bounded by their actual chain.
    except OSError:
        return None, "worker cgroup unreadable", []
    else:
        try:
            if worker.resolve(strict=True) != worker or not worker.is_dir():
                return None, "worker cgroup invalid", []
        except (OSError, RuntimeError):
            return None, "worker cgroup unreadable", []
        if not skip_worker:
            ancestors(worker)

    capacity = []  # факты каждой группы с потолком
    visibility_unknown = None
    for group in sorted(groups):
        values = {}
        missing = []
        for name in ("high", "max", "current"):
            filename = f"memory.{name}"
            path = group / filename
            try:
                raw = _read_small(path).strip()
            except FileNotFoundError:
                missing.append(filename)
                continue
            except (OSError, UnicodeError):
                return None, f"{filename} unreadable", []
            if raw == "max" and name != "current":
                values[name] = None
            elif re.fullmatch(r"[0-9]{1,20}", raw):
                values[name] = int(raw)
            else:
                return None, f"{filename} invalid", []
        if len(missing) == 3:
            # Нет всех трёх файлов: у группы выключен memory controller (или это
            # корень) — память учитывается у предка, его и меряем дальше по цепочке.
            continue
        if missing:
            return None, f"{missing[0]} missing", []
        if group == root:
            # These interfaces exist only on non-root cgroups. A namespace or
            # subtree mount can make one appear as '/', hiding stricter parents.
            visibility_unknown = "cgroup root may hide ancestors"
        limits = [values[name] for name in ("high", "max")
                  if values[name] is not None]
        if limits:
            current = values["current"]
            if kind == "tests" and (_my_priority() == "ci" or NIGHT_CACHE_FREE):
                try:
                    rows = [line.split() for line in _read_small(group / "memory.stat").splitlines()]
                    fields = dict(rows)
                    if len(fields) != len(rows):
                        raise ValueError("memory.stat repeats a key")
                    names = ("inactive_file", "file_dirty", "file_writeback", "active_file", "file", "anon")
                    # The first three are required; without the rest only the inactive cache counts.
                    values = [fields[name] if name in names[:3] else fields.get(name) for name in names]
                    if not all(value is None or re.fullmatch(r"[0-9]{1,20}", value) for value in values):
                        raise ValueError("memory.stat is not numeric")
                    inactive, dirty, writeback, active, file, anon = (
                        None if value is None else int(value) for value in values)
                    if inactive <= current and dirty + writeback <= current:
                        # Slab is excluded because a live reference may hold it. Clean active page
                        # cache is evicted like the inactive one (#757): an idle runner held 1.35 GB
                        # of it and refused its own tests. A cache counts only while the group's own
                        # totals can hold it.
                        cache = 0
                        if (file is None or inactive <= file) and (anon or 0) + inactive <= current:
                            cache = inactive
                        if (None not in (active, file, anon) and inactive + active <= file
                                and anon + file <= current):
                            cache = inactive + active
                        current -= max(0, cache - dirty - writeback)
                except (OSError, UnicodeError, ValueError, KeyError):
                    pass  # Missing or invalid statistics do not relax admission.
            capacity.append(MemoryGroup(group, min(limits), current))
    head = min((row.headroom()[0] for row in capacity), default=None)
    return head, visibility_unknown, capacity


def _parent_head_mb() -> int | None:
    """Compatibility view; resources() also exposes unknown measurement state."""
    return _memory_capacity()[0]


def _blocked_memory_detail(group: MemoryGroup) -> str:
    """Diagnostic only. Never count potentially reclaimable cache as free here.

    #1144: чем занята память группы — anon, inactive_file, active_file и оба slab,
    каждое в МиБ. Нет поля или оно негодно — этого поля в строке нет, остальные
    печатаются; anon и inactive_file, больше самой группы, недостоверны и не печатаются."""
    name = "orca-worker.service" if group.path == (
        CGROUP_ROOT / "system.slice" / "orca-worker.service"
    ) else "caller/ancestor"
    try:
        rows = [line.split() for line in _read_small(group.path / "memory.stat").splitlines()]
    except (OSError, UnicodeError, ValueError):
        return name
    stats = dict(row for row in rows if len(row) == 2)  # строка без значения не прячет остальные
    sizes = {key: int(stats[key]) for key in
             ("anon", "inactive_file", "active_file", "slab_reclaimable", "slab_unreclaimable")
             if re.fullmatch(r"[0-9]{1,20}", stats.get(key, ""))}
    if sizes.get("anon", 0) + sizes.get("inactive_file", 0) > group.current:
        sizes = {key: size for key, size in sizes.items() if key not in ("anon", "inactive_file")}
    parts = [f"{key}={size // 2**20} MiB" for key, size in sizes.items()]
    if parts:
        return f"{name}, " + ", ".join(parts)
    return name


def _memory_wait_note(res: dict) -> str:
    if res.get("memory_unknown"):
        return f"; memory unknown: {res['memory_unknown']}"
    if res["mem_ok"]:
        return ""
    head = res.get("cgroup_head_mb")
    if head is not None:
        needed = res.get("cgroup_needed_mb")
        suffix = f" (нужно {needed})" if needed is not None else ""
        detail = res.get("blocked_memory_detail")
        return f"; cgroup headroom {head} MiB{suffix}" + (f"; {detail}" if detail else "")
    # Старые фейковые dict без пары тесной группы — прежний вывод без «нужно».
    head = res.get("parent_head_mb")
    return f"; cgroup headroom {head} MiB" if head is not None else ""


def _cpu_pressure_psi() -> float | None:
    """PSI процессора группы orca-worker.service: строка some, поле avg60.

    23.10 (дефект в DEFECTS.md): load1 считается по всему хосту и отстаёт от
    реального голода CPU службы, на которой живут все панели. None — служба не
    найдена или файл не читается/не разбирается; это неизвестная PSI.
    """
    return _pressure_psi("cpu.pressure")


def _io_pressure_psi() -> float | None:
    """PSI ввода-вывода той же службы (Б2): тот же разбор, None — неизвестно."""
    return _pressure_psi("io.pressure")


def _pressure_psi(filename: str) -> float | None:
    service = _worker_service_dir()
    if service is None:
        return None
    try:
        text = (service / filename).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] != "some":
            continue
        for field in fields[1:]:
            name, eq, value = field.partition("=")
            if eq and name == "avg60":
                try:
                    pressure = float(value)
                except ValueError:
                    return None
                return pressure if 0 <= pressure <= 100 else None
        return None
    return None


def _host_mem_full_psi() -> float | None:
    """Keep the original gates if host telemetry is unavailable or invalid."""
    try:
        text = PROC_PRESSURE_MEMORY.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] != "full":
            continue
        for field in fields[1:]:
            name, eq, value = field.partition("=")
            if eq and name == "avg60":
                try:
                    pressure = float(value)
                except ValueError:
                    return None
                return pressure if math.isfinite(pressure) and 0 <= pressure <= 100 else None
        return None
    return None


def _load1() -> float:
    """Read the one-minute load average, retaining the existing fallback."""
    try:
        return float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _cpu_psi_limit(kind: str | None) -> float:
    """Порог PSI cpu вида: tests — свой (решение владельца 11.11), прочие — общий."""
    return TESTS_MAX_CPU_PSI if kind == "tests" else MAX_CPU_PSI


def _cpu_ok(cpu_psi: float | None, kind: str | None) -> bool:
    """PSI cpu вида в норме; неизвестное значение — по REQUIRE_CPU_PSI (fail-open)."""
    return cpu_psi <= _cpu_psi_limit(kind) if cpu_psi is not None else not REQUIRE_CPU_PSI


def memory_burst_blocker(new_limit: int | None = None, *, new_max: int | None = None,
                         host_reserve: int = 0) -> tuple[bool, str]:
    """Read-only capacity advice for a normal local lane, never a permit grant."""
    if _my_priority() != "local" or os.environ.get("HW_PERMIT_OWN_CGROUP") == "1":
        return False, "not a normal local lane"
    _, unknown, groups = _memory_capacity("lane")
    if unknown:
        return False, unknown
    worker = CGROUP_ROOT.resolve() / WORKER_UNIT.lstrip("/")
    own = next((row for row in groups if row.path == worker), None)
    if own is None or own.headroom()[0] >= own.headroom()[1]:
        return False, "orca-worker.service is not blocking admission"
    if any(row.headroom()[0] < row.headroom()[1] for row in groups if row != own):
        return False, "another cgroup also blocks admission"
    available_kib = _meminfo_fields().get("MemAvailable", 0)
    if available_kib / 1000 < MIN_AVAILABLE_MB:
        return False, "host memory also blocks admission"
    if not _cpu_ok(_cpu_pressure_psi(), "lane"):
        return False, "CPU PSI also blocks admission"
    if new_limit is not None:
        room, needed = own._replace(limit=new_limit).headroom()
        if room < needed:
            return False, "burst would not clear the worker admission threshold"
    if new_max is not None:
        growth = max(0, new_max - own.current)
        if available_kib * 1024 - growth < host_reserve:
            return False, "insufficient spare host RAM after reserve"
        for row in groups:
            if row.path in worker.parents:
                room, needed = row._replace(current=row.current + growth).headroom()
                if room < needed:
                    return False, "burst would consume an ancestor's admission headroom"
    return True, "orca-worker.service"


def resources(kind: str | None = None) -> dict:
    """Доступная память (МБ) и нагрузка за 1 минуту; ядра — как множитель.

    Наряд mem-reaper п.2: кроме MemAvailable хоста проверяется запас каждой
    группы цепочки с потолком (владелец 29.10 — нужный запас: половина её
    потолка, но не больше MIN_AVAILABLE_MB): упёршаяся в потолок служба
    тормозится ядром, хотя на хосте память есть, а CI-раннер с потолком
    службы 2 ГиБ не наберёт 3 ГиБ запаса. Неизвестные ограничения памяти
    запрещают новый тяжёлый старт.
    Наряд permit-cpu-psi: тот же файл cgroup даёт PSI процессора (some avg60);
    HW_PERMIT_REQUIRE_CPU_PSI=1 запрещает новые старты при неизвестной PSI.
    Без этого opt-in сохраняется прежний fail-open для совместимости.
    Подсказка при ожидании берёт оба числа из самой тесной группы цепочки
    (минимальная разница «запас − нужно»): cgroup_head_mb и cgroup_needed_mb.
    Missing host memory telemetry preserves the existing admission rules.
    """
    fields = _meminfo_fields()
    available_mb = fields.get("MemAvailable", 0) / 1000
    load1 = _load1()
    cores = os.cpu_count() or 1
    parent_head, memory_unknown, groups = _memory_capacity(kind)
    capacity = [row.headroom() for row in groups]
    # Самая тесная группа: её запас и её порог идут в подсказку вместе.
    tightest = (
        min(capacity, key=lambda item: item[0] - item[1])
        if capacity else (None, None)
    )
    cpu_psi = _cpu_pressure_psi()
    io_psi = _io_pressure_psi()
    return {
        "available_mb": round(available_mb),
        # Б2: MemAvailable в МиБ (КиБ/1024), в одной единице с резервом и потреблением держателей
        "available_mib": round(fields.get("MemAvailable", 0) / 1024),
        "load1": round(load1, 2),
        "cores": cores,
        "parent_head_mb": parent_head,
        "blocked_memory_detail": (
            _blocked_memory_detail(groups[capacity.index(tightest)])
            if capacity and tightest[0] < tightest[1] else None
        ),
        "cgroup_head_mb": tightest[0],
        "cgroup_needed_mb": tightest[1],
        "memory_unknown": memory_unknown,
        "cpu_psi": cpu_psi,
        "io_psi": io_psi,
        "host_mem_psi": _host_mem_full_psi(),
        # только вид tests и только по измерению: порог 0 или неизвестное значение не блокируют
        "io_ok": not (kind == "tests" and MAX_IO_PSI > 0
                      and io_psi is not None and io_psi > MAX_IO_PSI),
        "mem_ok": memory_unknown is None and available_mb >= MIN_AVAILABLE_MB
        and all(room >= needed for room, needed in capacity),
        "load_ok": load1 <= MAX_LOAD_PER_CORE * cores,
        "cpu_ok": _cpu_ok(cpu_psi, kind),
    }


# --- Слоты --------------------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ppid(pid: int) -> int | None:
    """Родитель процесса по /proc/<pid>/stat; None если недоступно (процесс
    исчез, нет прав, нет /proc)."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        rest = text.rsplit(")", 1)[1].split()  # comm в скобках может содержать пробелы
        return int(rest[1])  # state, ppid, ...
    except (IndexError, ValueError):
        return None


# --- Группы процессов держателя (отмена CI гасит дерево до возврата слота) ------
#
# Слот возвращается только после ПОДТВЕРЖДЁННОЙ пустоты группы. Состояний три:
# empty (пусто) -> слот свободен; busy (занято) -> занят; unknown (неизвестно) ->
# тоже занят: под возможно живыми процессами слот не освобождаем и ничего не
# сигналим. Навсегда это не блокирует: каждая попытка acquire проверяет заново.

GROUP_EMPTY_WAIT_S = 10.0  # сколько ждём пустую группу после SIGKILL
CHILD_REAP_WAIT_S = 5.0  # сколько ждём завершения прямого ребёнка (zombie)
_STARTTIME_IDX = 19  # поле 22 stat; в списке после "comm)" оно под номером 19


class GroupState(NamedTuple):
    status: str  # "empty" | "busy" | "unknown"
    why: str
    pids: tuple  # живые члены группы, которые можно сигналить
    leader: bool  # лидер группы наш и жив -> можно killpg


KILL_GRACE_DEFAULT_S = 20.0
KILL_GRACE_MAX_S = 300.0
_warned_grace: set = set()


def _kill_grace_s() -> float:
    """HW_PERMIT_KILL_GRACE_S: только конечное число в [0, 300]; иначе умолчание
    20 с и одна строка предупреждения в stderr (на каждое неверное значение один раз)."""
    raw = os.environ.get("HW_PERMIT_KILL_GRACE_S")
    if raw is None:
        return KILL_GRACE_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and 0.0 <= value <= KILL_GRACE_MAX_S:
        return value
    if raw not in _warned_grace:
        _warned_grace.add(raw)
        print(f"hw-permit: HW_PERMIT_KILL_GRACE_S={raw!r} не годится (нужно число "
              f"от 0 до {KILL_GRACE_MAX_S:g}); беру {KILL_GRACE_DEFAULT_S:g} с", file=sys.stderr)
    return KILL_GRACE_DEFAULT_S


def _uid_of_pid(pid: int) -> int | None:
    """uid процесса; None — процесс уже исчез; прочие ошибки поднимаются."""
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except (FileNotFoundError, ProcessLookupError):
        return None


def _read_stat_fields(pid: int):
    """Поля /proc/<pid>/stat после comm (state, ppid, pgrp, ...); None — процесса нет."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    return text.rsplit(")", 1)[1].split()  # comm в скобках может содержать пробелы


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _scan_group(pgid: int):
    """[(pid, starttime, uid)] живых (не зомби) процессов группы; None — /proc не прочитан."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    out = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            fields = _read_stat_fields(int(name))
            if fields is None or fields[0] == "Z" or int(fields[2]) != pgid:
                continue
            uid = _uid_of_pid(int(name))
            if uid is not None:
                out.append((int(name), int(fields[_STARTTIME_IDX]), uid))
        except (OSError, IndexError, ValueError):
            return None
    return out


def _group_members(pgid: int):
    """Pid живых процессов группы; [] — членов нет; None — /proc не прочитан."""
    scan = _scan_group(pgid)
    return None if scan is None else [pid for pid, _st, _uid in scan]


def _group_identity(pgid: int) -> dict:
    """Устойчивая идентичность группы: pgid + starttime лидера + boot_id + uid."""
    fields = _read_stat_fields(pgid)
    boot = _boot_id()
    if fields is None or boot is None:
        raise OSError(f"не удалось снять идентичность группы {pgid}")
    return {"pgid": pgid, "leader_starttime": int(fields[_STARTTIME_IDX]),
            "boot_id": boot, "uid": os.getuid()}


_WHY_REBOOT = "после перезагрузки группы нет"


def _group_state(rec: dict) -> GroupState:
    """Состояние группы по записи с идентичностью (см. _group_identity). Путь без cgroup:
    лучшее усилие, пустоту не доказывает."""
    pgid, start, boot, uid = (rec.get(k) for k in ("pgid", "leader_starttime", "boot_id", "uid"))
    if (not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1
            or pgid == os.getpgrp()):
        return GroupState("unknown", f"небезопасный pgid {pgid!r} в записи", (), False)
    if not (isinstance(start, int) and isinstance(boot, str) and isinstance(uid, int)):
        return GroupState("unknown", "в записи нет идентичности группы", (), False)
    now_boot = _boot_id()
    if now_boot is None:
        return GroupState("unknown", "boot_id не читается", (), False)
    if now_boot != boot:
        return GroupState("empty", _WHY_REBOOT, (), False)
    try:
        lead = _read_stat_fields(pgid)
        members = _scan_group(pgid)
        lead_uid = _uid_of_pid(pgid) if lead is not None else None
    except (OSError, IndexError, ValueError) as exc:
        return GroupState("unknown", f"ошибка чтения /proc: {exc}", (), False)
    if members is None:
        return GroupState("unknown", "ошибка чтения /proc", (), False)
    if lead is not None and int(lead[_STARTTIME_IDX]) != start:
        return GroupState("empty", f"pid {pgid} теперь чужая группа", (), False)
    me = os.getuid()
    if uid != me:
        return GroupState("unknown", "группа чужого uid", (), False)
    leader = lead is not None and lead_uid is not None
    if leader and lead_uid != uid:
        return GroupState("unknown", "лидер группы чужого uid", (), False)
    ours = members if leader else [m for m in members if m[1] >= start]
    if any(u != me for _pid, _st, u in ours):
        return GroupState("unknown", "в группе процесс чужого uid", (), False)
    if not ours:
        return GroupState("empty", "группа пуста", (), False)
    return GroupState("busy", f"в группе {len(ours)} процесс(ов)",
                      tuple(pid for pid, _st, _u in ours), leader)


def _proc_pids():
    """Номера процессов из /proc (подсказки для перебора); None — /proc не прочитан."""
    try:
        return [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return None


def _leader_not_replaced(pgid: int, start: int) -> bool:
    """Лидера нет либо это тот же процесс (starttime записи); иначе pgid уже чужой."""
    try:
        lead = _read_stat_fields(pgid)
    except (OSError, IndexError, ValueError):
        return False
    return lead is None or int(lead[_STARTTIME_IDX]) == start


_WHY_NO_PIDFD = "нет pidfd"


def _have_pidfd() -> bool:
    """В этом Python и ядре есть pidfd (os.pidfd_open и signal.pidfd_send_signal)."""
    return hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")


def _signal_member(pid: int, rec: dict, signum: int) -> None:
    """Сигнал одному процессу через его pidfd, если он член группы записи.

    Номер процесса не доверяем: pidfd привязан к самому процессу, проверка
    (pgid, starttime, uid, живость по тому же fd) и сигнал относятся к одному
    и тому же процессу. Не по числу: ни killpg, ни os.kill."""
    pgid, start, uid = rec["pgid"], rec["leader_starttime"], rec["uid"]
    try:
        fd = os.pidfd_open(pid)
    except (OSError, AttributeError):
        return  # процесса нет, либо ядро/Python без pidfd: никого не сигналим
    try:
        try:
            fields = _read_stat_fields(pid)
            owner = _uid_of_pid(pid)
            signal.pidfd_send_signal(fd, 0)  # всё ещё тот же, живой процесс
        except (OSError, IndexError, ValueError):
            return
        if fields is None or owner is None or fields[0] == "Z":
            return
        started = int(fields[_STARTTIME_IDX])
        if (int(fields[2]) != pgid or owner != uid or started < start
                or (pid == pgid and started != start)
                or not _leader_not_replaced(pgid, start)):
            return
        signal.pidfd_send_signal(fd, signum)
    except (OSError, ValueError, IndexError):
        pass
    finally:
        os.close(fd)


def _signal_group(rec: dict, signum: int) -> None:
    """Сигнал только проверенным членам группы записи (каждому через его pidfd)."""
    for pid in _proc_pids() or ():
        _signal_member(pid, rec, signum)


def _wait_not_busy(rec: dict, limit_s: float) -> GroupState:
    deadline = time.monotonic() + limit_s
    while True:
        state = _group_state(rec)
        if state.status != "busy" or time.monotonic() >= deadline:
            return state
        time.sleep(0.05)


def _terminate_group(rec: dict) -> GroupState:
    """SIGTERM, grace, повторный SIGKILL до пустоты (не дольше GROUP_EMPTY_WAIT_S).

    Итог: empty / busy / unknown. Неизвестное состояние и небезопасные группы
    не сигналит вовсе. SIGKILL повторяется: внук мог форкнуть между сканом и сигналом."""
    state = _group_state(rec)
    if state.status != "busy":
        return state
    if not _have_pidfd():
        # без pidfd сигнал по номеру небезопасен (номер мог уйти другому процессу), а
        # пустоту без cgroup не доказать: слот остаётся занятым
        return GroupState("unknown", f"{_WHY_NO_PIDFD}: по номеру не сигналим, "
                          "пустота группы не доказана", state.pids, state.leader)
    _signal_group(rec, signal.SIGTERM)
    state = _wait_not_busy(rec, _kill_grace_s())
    deadline = time.monotonic() + GROUP_EMPTY_WAIT_S
    while state.status == "busy":
        _signal_group(rec, signal.SIGKILL)
        time.sleep(0.05)
        state = _group_state(rec)
        if time.monotonic() >= deadline:
            break
    return state


# --- Лист cgroup на прогон: пустоту доказывает ядро ------------------------------
#
# Держатель находит делегированный корень (ближайший предок своей cgroup с именем
# *.service, каталог которого принадлежит нашему uid) и заводит в нём лист на прогон.
# Помощник входит в лист ДО exec, поэтому все потомки команды (в том числе setsid и
# форкающие во время гашения) остаются в листе. Гашение: SIGTERM, grace, запись в
# cgroup.kill; пустота — только `populated 0` в cgroup.events; затем rmdir листа.
# Без делегирования прогон идёт по группе процессов (_terminate_group), запись
# держателя помечена `proof: none`: это лучшее усилие, пустоту оно не доказывает.
# Рамка кооперативных процессов — в docstring модуля.

HELPER_ENTER_WAIT_S = 30.0  # сколько ждём «вошёл» от помощника
LEAF_POLL_S = 0.02
_NO_CGROUP_NOTE = "hw-permit: cgroup не делегирован: очистка без доказательства"


LEAF_BASE = "hw-permit-"  # жёсткий служебный префикс: чужое имя лист не получает
_warned_prefix: set[str] = set()


def _leaf_prefix() -> str:
    """`hw-permit` или `hw-permit-<суффикс>`; переменная может только ДОПОЛНЯТЬ базу."""
    raw = os.environ.get("HW_PERMIT_LEAF_PREFIX")
    if raw is None or raw in ("", LEAF_BASE[:-1]):
        return LEAF_BASE[:-1]
    if re.fullmatch(re.escape(LEAF_BASE) + r"[a-z0-9]+(?:-[a-z0-9]+)*", raw) and len(raw) <= 64:
        return raw
    if raw not in _warned_prefix:
        _warned_prefix.add(raw)
        print(f"hw-permit: HW_PERMIT_LEAF_PREFIX должен начинаться с {LEAF_BASE!r}; "
              "значение игнорируется", file=sys.stderr)
    return LEAF_BASE[:-1]


def _my_cgroup_parts() -> tuple[list[str], int] | None:
    """(компоненты своей cgroup, число компонентов до ближайшей *.service включительно)."""
    try:
        text = _read_small(PROC_CGROUP)
    except (OSError, UnicodeError):
        return None
    mine = next((ln[3:] for ln in text.splitlines() if ln.startswith("0::")), None)
    if mine is None:
        return None
    parts = [p for p in mine.strip("/").split("/") if p]
    for end in range(len(parts), 0, -1):
        if parts[end - 1].endswith(".service"):
            return parts, end
    return None


def _delegated_root() -> Path | None:
    """Ближайший предок своей cgroup с именем *.service, где можно создавать листы;
    None — делегирования нет."""
    found = _my_cgroup_parts()
    if found is None:
        return None
    parts, end = found
    root = CGROUP_ROOT.joinpath(*parts[:end])
    try:
        uid = os.getuid()
        if (os.stat(root).st_uid != uid or os.stat(root / "cgroup.procs").st_uid != uid
                or not os.access(root, os.W_OK | os.X_OK)):
            return None
    except OSError:
        return None
    return root


def _parse_leaf_name(name: str) -> tuple[str, int] | None:
    """(kind, слот) для имени `hw-permit[-<a-z0-9>…]-<kind>-<слот>-<pid>-<8 hex>`, иначе None.
    fullmatch без `$`: перевод строки в конце имя не пропускает."""
    kinds = "|".join(re.escape(k) for k in SLOTS)
    m = re.fullmatch(rf"{re.escape(LEAF_BASE[:-1])}(?:-[a-z0-9]+)*"
                     rf"-({kinds})-([0-9]{{1,9}})-([0-9]{{1,9}})-[0-9a-f]{{8}}", name)
    if m is None or int(m.group(3)) < 1:  # pid положительный
        return None
    return m.group(1), int(m.group(2))


def _is_leaf_name(name: str) -> bool:
    return _parse_leaf_name(name) is not None


def _leaf_parent() -> Path | None:
    """Где заводить лист: внутри текущего листа hw-permit (вложенный запуск другого вида),
    иначе в делегированном корне. Рядом с внешним листом нельзя: отмена внешнего
    не достала бы внуков внутреннего."""
    root = _delegated_root()
    if root is None:
        return None
    parts, end = _my_cgroup_parts()
    if any(_is_leaf_name(p) for p in parts[end:]):
        # мы внутри проверенного листа (возможно, в его обычной подгруппе): новый лист
        # заводим в ТЕКУЩЕЙ cgroup, то есть внутри внешнего, как бы глубоко мы ни зашли
        return CGROUP_ROOT.joinpath(*parts)
    return root


def _make_leaf(kind: str, index: int) -> Path | None:
    """Новый пустой лист; None — делегирования нет."""
    parent = _leaf_parent()
    if parent is None:
        return None
    for _ in range(8):
        leaf = parent / f"{_leaf_prefix()}-{kind}-{index}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            os.mkdir(leaf, 0o755)
        except FileExistsError:
            continue
        except OSError:
            return None
        return leaf
    return None


def _leaf_identity(leaf: Path) -> dict:
    """Идентичность листа для записи держателя: путь и inode (это cgroup id)."""
    boot = _boot_id()
    if boot is None:
        raise OSError("boot_id не читается")
    return {"proof": "cgroup", "cg_leaf": str(leaf), "cg_ino": os.stat(leaf).st_ino,
            "boot_id": boot, "uid": os.getuid()}


def _read_at(dir_fd: int, name: str, limit: int = 4096) -> str:
    """Читает файл каталога, закреплённого дескриптором (не через путь)."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        return os.read(fd, limit).decode("utf-8")
    finally:
        os.close(fd)


def _leaf_populated(leaf: Path, fd: int | None = None) -> bool | None:
    """`populated` из cgroup.events листа (учитывает поддерево); None — не прочитать.
    С fd читается из закреплённого каталога, а не по пути."""
    try:
        text = _read_at(fd, "cgroup.events") if fd is not None \
            else _read_small(leaf / "cgroup.events")
    except (OSError, UnicodeError):
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "populated" and value.strip() in ("0", "1"):
            return value.strip() == "1"
    return None


def _leaf_name_ok(name: str, kind: str, index: int) -> bool:
    """Лист связан со слотом записи: вид и номер слота в имени совпадают."""
    return _parse_leaf_name(name) == (kind, index)


def _leaf_path_ok(path: Path, kind: str, index: int) -> bool:
    """Запись лежит в домашнем каталоге и подделываема: трогаем только свой лист слота
    внутри СВОЕГО делегированного корня (первый компонент — лист, глубже возможны подгруппы)."""
    root = _delegated_root()
    if root is None or not path.is_absolute() or ".." in path.parts:
        return False
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    # первый компонент под корнем обязан быть листом; ниже допустимы обычные подгруппы
    # (команда внутри листа могла создать `workers`), последний связан со слотом
    return (bool(rel.parts) and _is_leaf_name(rel.parts[0])
            and _leaf_name_ok(path.name, kind, index))


def _sibling_leaf_ok(path: Path, kind: str, index: int) -> bool:
    """Лист этого вида и слота прямо в соседнем *.service под тем же родителем.

    Прогон, отменённый на другом раннере, оставляет там запись и пустой лист, а новый прогон
    на этом раннере иначе ждал бы слот, пока на тот раннер не придёт задание. Чужой лист можно
    только признать пустым и убрать; процессы в нём не трогаем никогда."""
    root = _delegated_root()
    if root is None or not path.is_absolute() or ".." in path.parts:
        return False
    try:
        rel = path.relative_to(root.parent)
    except ValueError:
        return False
    return (len(rel.parts) == 2 and rel.parts[0].endswith(".service")
            and rel.parts[0] != root.name and _leaf_name_ok(path.name, kind, index))


def _leaf_check(rec: dict, kind: str, index: int) -> tuple[str, str]:
    """(gone | busy | drained | unknown, причина). gone — листа нет, он пересоздан или
    была перезагрузка; drained — лист пуст, но ещё не удалён."""
    leaf, ino, boot = rec.get("cg_leaf"), rec.get("cg_ino"), rec.get("boot_id")
    if not (isinstance(leaf, str) and isinstance(ino, int) and not isinstance(ino, bool)
            and isinstance(boot, str)):
        return "unknown", "в записи нет идентичности листа cgroup"
    now_boot = _boot_id()
    if now_boot is None:
        return "unknown", "boot_id не читается"
    if now_boot != boot:
        return "gone", "после перезагрузки листа нет"
    path = Path(leaf)
    sibling = False
    if not _leaf_path_ok(path, kind, index):
        sibling = _sibling_leaf_ok(path, kind, index)
        if not sibling:
            return "unknown", f"небезопасный путь листа {leaf!r}"
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return "gone", "лист отсутствует"
    except OSError as exc:
        return "unknown", f"лист не прочитан: {exc}"
    if not stat.S_ISDIR(st.st_mode) or st.st_ino != ino:
        return "gone", "лист пересоздан"
    if st.st_uid != os.getuid():
        return "unknown", "лист чужого uid"
    populated = _leaf_populated(path)
    if populated is None:
        return "unknown", "cgroup.events не читается"
    if sibling and populated:
        return "unknown", f"в листе соседнего раннера есть процессы: {leaf!r}"
    return ("busy", "в листе есть процессы") if populated else ("drained", "лист пуст, не удалён")


def _leaf_state(rec: dict, kind: str, index: int) -> GroupState:
    tag, why = _leaf_check(rec, kind, index)
    status = {"gone": "empty", "unknown": "unknown"}.get(tag, "busy")
    return GroupState(status, why, (), False)


def _each_dir(fd: int):
    """Каталог fd и его потомки-cgroup (процесс внутри мог создать подгруппы); потомки
    открываются относительно родителя без перехода по ссылкам."""
    yield fd
    try:
        names = os.listdir(fd)
    except OSError:
        return
    for name in names:
        try:
            sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            continue  # файл, ссылка или каталог уже исчез
        try:
            yield from _each_dir(sub)
        finally:
            os.close(sub)


def _pids_at(fd: int) -> list[int]:
    try:
        return [int(x) for x in _read_at(fd, "cgroup.procs", 1 << 20).split()]
    except (OSError, UnicodeError, ValueError):
        return []


def _term_leaf(fd: int, signum: int) -> None:
    """Вежливый сигнал всем из cgroup.procs: через pidfd, номер сверяется после открытия.
    Без pidfd мягкая фаза пропускается (с записью причины): дальше cgroup.kill листа."""
    if not _have_pidfd():
        print(f"hw-permit: {_WHY_NO_PIDFD}: мягкий сигнал пропущен, дальше cgroup.kill",
              file=sys.stderr)
        return
    for dfd in _each_dir(fd):
        for pid in _pids_at(dfd):
            if pid == os.getpid():
                continue
            try:
                pfd = os.pidfd_open(pid)
            except (OSError, AttributeError):
                continue
            try:
                if pid in _pids_at(dfd):
                    signal.pidfd_send_signal(pfd, signum)
            except (OSError, ValueError):
                pass
            finally:
                os.close(pfd)


def _wait_leaf_empty(leaf: Path, limit_s: float, tick=None, fd: int | None = None) -> bool | None:
    """True — `populated 0`; False — к концу limit_s ещё есть процессы; None — не прочитать.
    tick() зовётся на каждом круге (собрать прямого ребёнка-зомби)."""
    deadline = time.monotonic() + limit_s
    while True:
        if tick is not None:
            tick()
        populated = _leaf_populated(leaf, fd)
        if populated is None:
            return None
        if not populated:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(LEAF_POLL_S)


def _remove_dirs(path: Path) -> None:
    """rmdir листа вместе с пустыми подгруппами (снизу вверх); пустоту проверило ядро."""
    with os.scandir(path) as it:
        subs = [Path(e.path) for e in it if e.is_dir(follow_symlinks=False)]
    for sub in subs:
        try:
            _remove_dirs(sub)
        except FileNotFoundError:
            continue  # вложенный держатель убрал свой лист сам
    os.rmdir(path)


def _remove_subdirs_at(fd: int) -> None:
    """rmdir потомков закреплённого листа снизу вверх (относительно дескриптора)."""
    for name in os.listdir(fd):
        try:
            sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            continue  # не каталог или уже исчез
        try:
            _remove_subdirs_at(sub)
        finally:
            os.close(sub)
        try:
            os.rmdir(name, dir_fd=fd)
        except FileNotFoundError:
            continue  # вложенный держатель убрал свой лист сам


def _same_dir(path: Path, ino: int) -> str:
    """"same" — путь ведёт в тот же каталог; "gone" — пути нет (FileNotFoundError) или там
    подтверждённо другой inode / не каталог; "unknown" — любая другая ошибка (EACCES и т. п.)."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError:
        return "unknown"
    return "same" if stat.S_ISDIR(st.st_mode) and st.st_ino == ino else "gone"


def _drop_leaf(leaf: Path | None) -> bool:
    """Убирает пустой лист (ранний отказ до старта команды); True — листа больше нет."""
    if leaf is None:
        return True
    if _wait_leaf_empty(leaf, GROUP_EMPTY_WAIT_S) is not True:
        return not leaf.exists()
    try:
        _remove_dirs(leaf)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _terminate_leaf(rec: dict, kind: str, index: int, tick=None) -> GroupState:
    """SIGTERM, grace, cgroup.kill; пусто = `populated 0`; затем rmdir. Слот можно
    отдавать только при status == empty."""
    tag, why = _leaf_check(rec, kind, index)
    if tag == "gone":
        return GroupState("empty", why, (), False)
    if tag == "unknown":
        return GroupState("unknown", why, (), False)
    leaf = Path(rec["cg_leaf"])
    # каталог закреплён дескриптором: чтение, cgroup.kill и rmdir потомков идут через него,
    # пересозданный по тому же пути лист не трогается
    try:
        fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return GroupState("empty", "лист отсутствует", (), False)
    except OSError as exc:
        return GroupState("unknown", f"лист не открыт: {exc}", (), False)
    try:
        ino = os.fstat(fd).st_ino
        if ino != rec["cg_ino"]:  # подменён между проверкой и открытием: старого нет
            return GroupState("empty", "лист пересоздан", (), False)

        def failed(reason: str) -> GroupState:
            # fd не читается или не пишется: если старый каталог убран с пути (ядро удаляет
            # лист только пустым), его процессов нет, то есть пусто ДЛЯ СТАРОГО; новый лист
            # на этом пути не трогаем и не удаляем
            if _same_dir(leaf, ino) == "gone":
                return GroupState("empty", "старый лист удалён", (), False)
            return GroupState("unknown", reason, (), False)

        if tag == "busy":
            _term_leaf(fd, signal.SIGTERM)
            done = _wait_leaf_empty(leaf, _kill_grace_s(), tick, fd)
            if done is False:
                try:
                    kfd = os.open("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        os.write(kfd, b"1")
                    finally:
                        os.close(kfd)
                except OSError as exc:
                    return failed(f"cgroup.kill не записан: {exc}")
                done = _wait_leaf_empty(leaf, GROUP_EMPTY_WAIT_S, tick, fd)
            if done is None:
                return failed("cgroup.events не читается")
            if done is False:
                return GroupState("busy", "лист не опустел за лимит", (), False)
        same = _same_dir(leaf, ino)  # перед rmdir путь обязан вести в тот же каталог
        if same == "unknown":
            return GroupState("unknown", "путь листа не прочитан, не удаляем", (), False)
        if same == "gone":
            if not os.path.lexists(leaf):
                return GroupState("empty", "старый лист удалён", (), False)
            return GroupState("unknown", "путь листа подменён, не удаляем", (), False)
        try:
            _remove_subdirs_at(fd)
            os.rmdir(leaf)
        except FileNotFoundError:
            pass
        except OSError as exc:
            return GroupState("busy", f"лист не удалён: {exc}", (), False)
        return GroupState("empty", "лист пуст и удалён", (), False)
    finally:
        os.close(fd)


def _sweep_empty_leaves(kind: str, index: int) -> None:
    """Пустые (`populated 0`) собственные листы этого вида и слота в своём корне, которых
    нет в живой записи, убираем rmdir'ом (kill не шлём): их держатель умер до записи.
    Зовётся под замком слота, когда записи нет или она очищена."""
    root = _delegated_root()
    if root is None:
        return
    prefix = f"{_leaf_prefix()}-{kind}-{index}-"
    try:
        with os.scandir(root) as it:
            found = [Path(e.path) for e in it
                     if e.name.startswith(prefix) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for leaf in found:
        if not _leaf_name_ok(leaf.name, kind, index):
            continue
        try:
            if os.stat(leaf).st_uid != os.getuid() or _leaf_populated(leaf) is not False:
                continue
            _remove_dirs(leaf)
        except OSError:
            continue


def _read_record(kind: str, index: int):
    try:
        data = json.loads(_read_regular_text(_holder_path(kind, index)))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_leaf_record(rec: dict) -> bool:
    return rec.get("proof") == "cgroup" or rec.get("cg_leaf") is not None


def _record_group_state(rec, kind: str, index: int) -> GroupState | None:
    """Состояние записи: лист cgroup, иначе группа процессов; None — ни того ни другого.
    Поля старых форматов (survivors, tree_cleanup_pending) игнорируются."""
    if not isinstance(rec, dict):
        return None
    if _is_leaf_record(rec):
        return _leaf_state(rec, kind, index)
    return _group_state(rec) if "pgid" in rec else None


def _terminate_record(rec: dict, kind: str, index: int) -> GroupState:
    return _terminate_leaf(rec, kind, index) if _is_leaf_record(rec) else _terminate_group(rec)


def _slot_blocked_by_group(kind: str, index: int) -> bool:
    state = _record_group_state(_read_record(kind, index), kind, index)
    return state is not None and state.status != "empty"


def _reap_orphan(kind: str, index: int) -> bool:
    """Под замком слота: гасит оставшуюся группу; True — слот можно отдавать.

    Запись удаляется только при подтверждённой пустоте. busy/unknown (в том числе
    cleanup_pending после неудачной очистки) — слот остаётся занятым."""
    rec = _read_record(kind, index)
    if _record_group_state(rec, kind, index) is None:
        _sweep_empty_leaves(kind, index)
        return True
    if _terminate_record(rec, kind, index).status != "empty":
        return False
    _holder_path(kind, index).unlink(missing_ok=True)
    _sweep_empty_leaves(kind, index)
    return True


# Помощник запуска ребёнка: без preexec_fn. PDEATHSIG, проверка родителя, вход в лист
# cgroup (если он есть), сообщение «вошёл» и блокировка на pipe-барьере, пока держатель
# не запишет идентичность. Держатель умер (канал закрыт) -> выход без exec.
_CHILD_HELPER = (
    "import ctypes, errno, os, signal, sys\n"
    "rfd, wfd, parent, leaf = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]\n"
    "ctypes.CDLL('libc.so.6', use_errno=True).prctl(1, signal.SIGKILL)\n"
    "if os.getppid() != parent:\n"
    "    os._exit(9)\n"
    "if leaf != '-':\n"
    "    try:\n"
    "        fd = os.open(leaf + '/cgroup.procs', os.O_WRONLY)\n"
    "        os.write(fd, str(os.getpid()).encode())\n"
    "        os.close(fd)\n"
    "    except OSError as exc:\n"
    "        print('hw-permit: не войти в cgroup', leaf, '-', exc, file=sys.stderr)\n"
    "        os._exit(8)\n"
    "os.write(wfd, b'e')\n"
    "os.close(wfd)\n"
    "if os.read(rfd, 1) != b'g':\n"
    "    os._exit(9)\n"
    "os.close(rfd)\n"
    "try:\n"
    "    os.execvp(sys.argv[5], sys.argv[5:])\n"
    "except OSError as exc:\n"
    "    print('hw-permit: не запустить', sys.argv[5], '-', exc, file=sys.stderr)\n"
    "    os._exit(127 if exc.errno == errno.ENOENT else 126)\n"
)


def _ancestor_pids(pid: int, limit: int = 4096) -> set[int]:
    """Цепочка живых предков процесса, до потери /proc или зацикливания."""
    chain: set[int] = set()
    current = pid
    for _ in range(limit):
        parent = _ppid(current)
        if parent is None or parent <= 1 or parent == current or parent in chain:
            break
        chain.add(parent)
        current = parent
    return chain


def _slot_held_by_ancestor(kind: str) -> int | None:
    """Индекс слота kind, уже занятого процессом-предком текущего вызова.

    Инцидент 24.09: CI держит слот tests обёрткой `hw_permit.py run`, а
    conftest.py Shopware внутри того же прогона просит ВТОРОЙ слот tests в
    главном процессе pytest-xdist — тот является потомком обёртки. При двух
    слотах оба заняты обёртками, их потомки ждут друг друга вечно. Проверка
    идёт цепочкой ppid из /proc, а не переменной окружения: уже запущенные
    старые обёртки её не ставят, но их потомков всё равно нужно пропускать.
    HW_PERMIT_HELD=<kind> (ставит cmd_run дочернему процессу) — быстрый путь,
    не замена проверке предков. Без /proc (не Linux) — None, прежнее
    поведение (ждать слот наравне со всеми)."""
    if not Path("/proc").is_dir():
        return None
    fast_path = os.environ.get("HW_PERMIT_HELD") == kind
    ancestors = None if fast_path else _ancestor_pids(os.getpid())
    for index in range(SLOTS[kind]):
        holder = _read_holder(kind, index)
        if holder is None:
            continue
        holder_pid = holder.get("pid")
        if not isinstance(holder_pid, int):
            continue
        if fast_path or holder_pid in ancestors:
            return index
    return None


def _my_repo_run() -> tuple[str, str]:
    """Репозиторий и прогон CI этого процесса; пусто, если окружение их не задаёт."""
    return (os.environ.get("GITHUB_REPOSITORY", "").strip(),
            os.environ.get("GITHUB_RUN_ID", "").strip())


def _repo_of(data: dict) -> str:
    value = data.get("repo")
    return value.strip() if isinstance(value, str) else ""


def _run_of(data: dict) -> str:
    value = data.get("run")
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _record(**fields) -> dict:
    repo, run = _my_repo_run()
    if repo:  # необязательные поля: старые читатели их игнорируют, у старых записей их нет
        fields["repo"] = repo
        if run:
            fields["run"] = run
            # Попытка прогона (ретрай GitHub): целое 1–6 цифр и больше нуля; иное —
            # поля нет, старые записи без attempt остаются валидными (сверка: no_attempt)
            attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "").strip()
            if re.fullmatch(r"[0-9]{1,6}", attempt) and int(attempt) > 0:
                fields["attempt"] = attempt
    fields["pid"] = os.getpid()
    fields["cwd"] = os.getcwd()
    fields["started"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return fields


_HW_RUN_JOB_ID_RE = re.compile(r"job-[0-9TZ-]+-[0-9a-f]{4,}")  # формат генератора job_id в hw-run
_WAIT_REASON_KEYS = frozenset({
    "slot_full", "reservation", "cpu_psi", "host_memory", "cgroup_memory",
    "io_psi", "load", "repo_limit", "priority",
})


def _sanitize_wait_reasons(reasons: dict[str, float | int] | None) -> dict[str, int] | None:
    """Оставить только allowlist машинных кодов причин ожидания с целыми секундами > 0."""
    if not isinstance(reasons, dict):
        return None
    clean: dict[str, int] = {}
    for key, val in reasons.items():
        if key not in _WAIT_REASON_KEYS or isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        sec = int(round(val))
        if sec > 0:
            clean[key] = sec
    return clean or None


def _log_slot_wait(kind: str, waited_s: int, granted: bool, slot_dir: Path | None = None,
                   reasons: dict[str, float | int] | None = None) -> None:
    """Строка в waits.jsonl рядом с файлами permit (аудит П7): сколько этот процесс
    ждал слот вида kind, с job_id из HW_RUN_JOB_ID (ставит hw-run, чужой формат — null),
    repo — короткое имя репозитория без путей (возврат 1 Codex) и опциональной
    разбивкой reasons (allowlist кодов -> секунды ожидания). Только kind/repo/reasons,
    без команд и прочего окружения; ensure_ascii — наружу идёт ASCII.
    Журнал — наблюдение: не ломает выдачу слота; на пути выдачи от него остаётся
    только запуск потока (_log_slot_wait_bg), сама запись идёт в потоке (возврат 1–4).
    Открытие неблокирующее (FIFO без читателя не вешает), файл после открытия — только
    свой обычный файл 0600, каталог — без симлинков на пути и своего uid; пишется
    вне замка допуска; любой сбой молча пропускается, наружу не выходит ничего."""
    base = SLOT_DIR if slot_dir is None else slot_dir  # путь снят в момент выдачи
    try:
        repo, _run = _my_repo_run()
        job_id = os.environ.get("HW_RUN_JOB_ID") or ""
        clean_reasons = _sanitize_wait_reasons(reasons)
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "kind": str(kind)[:64],
            "job_id": job_id if _HW_RUN_JOB_ID_RE.fullmatch(job_id) else None,
            "repo": repo.strip().rsplit("/", 1)[-1][:64] or None,
            "waited_s": max(0, int(waited_s)),
            "granted": bool(granted),
            **({"reasons": clean_reasons} if clean_reasons else {}),
        }
        payload = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            dir_stat = os.lstat(base)
        except OSError:
            base.mkdir(parents=True, exist_ok=True)
            dir_stat = os.lstat(base)
        if (not stat.S_ISDIR(dir_stat.st_mode) or stat.S_ISLNK(dir_stat.st_mode)
                or dir_stat.st_uid != os.getuid()
                or os.path.realpath(base) != os.path.abspath(base)):
            return
        fd = os.open(base / "waits.jsonl",
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            file_stat = os.fstat(fd)
            if (not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.getuid()
                    or stat.S_IMODE(file_stat.st_mode) & 0o077):
                return  # чужой тип, владелец или режим (не 0600-приватный) — не пишем
            os.write(fd, payload)
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 — журнал — наблюдение: его исключения наружу не выходят
        pass


def _log_slot_wait_bg(kind: str, waited_s: int, granted: bool,
                      reasons: dict[str, float | int] | None = None) -> None:
    """Наблюдение в стороне от выдачи (возврат 2 Codex): строку журнала пишет
    поток-демон, выдача слота и отказ по таймауту не ждут записи (только запуск потока); поток делает
    одну попытку записи и завершается, сбои глотает сама запись. Обрыв потока при
    выходе процесса — обрубок строки, читатели битые строки пропускают."""
    try:  # нельзя завести поток (лимит потоков/памяти) — строки нет, выдача не ломается
        # каталог и копия reasons снимаются здесь, в момент выдачи: поток не читает глобаль позже
        reasons_copy = dict(reasons) if reasons else None
        threading.Thread(target=_log_slot_wait, args=(kind, waited_s, granted, SLOT_DIR, reasons_copy),
                         name="hw-permit-waitlog", daemon=True).start()
    except Exception:  # noqa: BLE001 — журнал — наблюдение (возврат 3 Codex)
        pass


_RESERVE_MAX_MB = 10_000_000


def _my_reserve_mb() -> int:
    """HW_PERMIT_RESERVE_MB (Б2): сколько МБ процесс заранее обещает занять; не число — 0."""
    raw = os.environ.get("HW_PERMIT_RESERVE_MB", "")
    return int(raw) if re.fullmatch(r"[0-9]{1,7}", raw) and int(raw) > 0 else 0


def _urgent_need_mb() -> int:
    """Запас, нужный urgent: HW_PERMIT_URGENT_RESERVE_MB, а без него обычный HW_PERMIT_RESERVE_MB."""
    return URGENT_RESERVE_MB if 0 < URGENT_RESERVE_MB <= _RESERVE_MAX_MB else _my_reserve_mb()


def _reserved_of(data: dict) -> int:
    """Резерв из записи держателя; старая запись и мусор дают 0."""
    value = data.get("reserved_mb")
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= _RESERVE_MAX_MB:
        return value
    return 0


_PROC_ROOT = "/proc"
_SHARED_ANON_TOLERANCE_KIB = 1024  # доля общих анонимных страниц, ниже которой замер считается чистым


def _has_leaf_identity(rec: dict) -> bool:
    return rec.get("cg_leaf") is not None and rec.get("cg_ino") is not None


def _leaf_current_mb(rec: dict) -> int:
    """Анонимная память проверенного листа cgroup держателя, МБ (memory.stat, поле anon).

    Кэш файлов не считается: MemAvailable его и так считает свободным. Лист не
    подтверждён (не busy, чужой, подменён, файл не читается) — 0: резерв обещан целиком.
    """
    kind, index = rec.get("kind"), rec.get("slot")
    if not (isinstance(kind, str) and kind in SLOTS and isinstance(index, int)
            and not isinstance(index, bool)):
        return 0
    try:
        tag, _ = _leaf_check(rec, kind, index)
        if tag != "busy":
            return 0
        for line in (Path(rec["cg_leaf"]) / "memory.stat").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition(" ")
            if name == "anon":
                return max(0, int(value)) // (1024 * 1024)
    except (OSError, ValueError, TypeError, KeyError):
        return 0
    return 0


def _holder_current_mb(rec: dict) -> int:
    """Сколько МБ резидентной памяти сейчас занимает группа держателя.

    Неизвестно (нет группы в записи, /proc не прочитан) — 0: резерв тогда считается
    обещанным целиком, допуск не ослабляется.
    """
    if _has_leaf_identity(rec):
        return _leaf_current_mb(rec)
    # mem_pgid: permit() не ведёт свою группу (pgid только у run), но замер памяти
    # нужен и ему, иначе занятое считалось бы ещё и обещанным. Только для замера:
    # отмена и проверка пустоты это поле не читают.
    pgid = rec.get("pgid", rec.get("mem_pgid"))
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return 0
    members = _group_members(pgid)
    if not members:
        return 0
    # Pss_Anon, а не RSS и не общий Pss: общие страницы форкнутых процессов делятся и не
    # считаются дважды, а файловые страницы уже входят в MemAvailable и резерв не гасят.
    # Не прочитано (нет smaps_rollup, нет строки Pss_Anon, нет прав) — процесс даёт 0.
    kib = slack = 0
    for pid in members:
        try:
            pss = anon = None
            for line in Path(f"{_PROC_ROOT}/{pid}/smaps_rollup").read_text(encoding="utf-8").splitlines():
                if line.startswith("Pss_Anon:"):
                    pss = int(line.split()[1])
                elif line.startswith("Anonymous:"):
                    anon = int(line.split()[1])
            if pss is None:
                continue
            # Анонимные страницы делятся с другим процессом: чтения идут по очереди, и доля
            # могла смениться между ними (родитель отпустил, потомок получил всё), сумма тогда
            # завышена, а churn такую ошибку не ограничивает. Согласованность не доказана --
            # замер не засчитывается, резерв обещан целиком.
            # Допуск общий на всю группу: погрешности процессов складываются, а не проверяются
            # по одной (200 процессов с малой долей дали бы сотни МиБ завышения).
            if anon is not None:
                slack += max(0, anon - pss)
                if slack > _SHARED_ANON_TOLERANCE_KIB:
                    return 0
            kib += pss
        except (OSError, ValueError, IndexError):
            continue
    return kib // 1024


def _reserve_currents(holders: list[dict]) -> list[int]:
    """Текущее потребление (МиБ) держателей с резервом; без резерва замер не нужен (0)."""
    return [_holder_current_mb(h) if _reserved_of(h) else 0 for h in holders]


def _reserve_outstanding(holders: list[dict], currents: list[int] | None = None) -> int:
    """Сумма (резерв минус текущее) по держателям; отрицательной у одного не бывает."""
    if currents is None:
        currents = _reserve_currents(holders)
    total = 0
    for holder, current in zip(holders, currents):
        reserved = _reserved_of(holder)
        if reserved:
            total += max(0, reserved - current)
    return total


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _slot_path(kind: str, index: int) -> Path:
    return SLOT_DIR / f"{kind}-{index}.lock"


def _holder_path(kind: str, index: int) -> Path:
    return SLOT_DIR / f"{kind}-{index}.json"


def _waiters_dir(kind: str) -> Path:
    return SLOT_DIR / f"{kind}.waiters"


_RESERVATION_TOKEN_RE = re.compile(r"[0-9a-f]{32}")


def _reservations_dir() -> Path:
    return SLOT_DIR / "reservations"


def _reservation_path(token: str) -> Path:
    """Путь резерва по token; чужой формат token — ValueError (это имя файла)."""
    if not _RESERVATION_TOKEN_RE.fullmatch(token):
        raise ValueError(f"небезопасный token резерва: {token!r}")
    return _reservations_dir() / f"{token}.json"


def _reservation_live(data: dict) -> bool:
    """Живой резерв: процесс резерва жив и TTL не вышел (самовосстановление)."""
    pid = data.get("pid")
    if not isinstance(pid, int) or not _alive(pid):
        return False
    expires = data.get("expires")
    return isinstance(expires, (int, float)) and time.time() < expires


def _read_reservation_data(path: Path):
    try:
        return json.loads(_read_regular_text(path))
    except (OSError, ValueError):
        return None


def _live_locked(path: Path, kind: str | None = None):
    """Строгая перечитка ПОД замком токена (refresh/consume): живая запись или
    None; мёртвая гасится здесь же. Чужой вид не трогается."""
    data = _read_reservation_data(path)
    if data is None:
        return None
    if kind is not None and data.get("kind") != kind:
        return None
    if not _reservation_live(data):
        path.unlink(missing_ok=True)
        return None
    return data


def _reservation_state(path: Path):
    """(состояние, запись) вне замка токена (возврат attempt 4, P1).

    live — живой резерв. busy — TTL истёк, но замок токена занят мутацией:
    запись считается живой (осторожность), иначе очистка удаляла бы резерв
    в окне refresh и слот переиспользовался вторым reserve (замер вердикта:
    slots=[0, 0]). dead — мёртвая: удалена под замком токена с перечиткой
    актуальной записи; NB-замок не блокирует чужой активный refresh.
    """
    data = _read_reservation_data(path)
    if data is None:
        return "dead", None
    if _reservation_live(data):
        return "live", data
    lock = path.with_suffix(".lock")
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return "busy", data
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "busy", data  # мутация в процессе — не удаляем
        try:
            fresh = _read_reservation_data(path)  # перечитка под замком
            if fresh is not None and _reservation_live(fresh):
                return "live", fresh
            path.unlink(missing_ok=True)
            return "dead", None
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _live_reservation(token: str, kind: str | None = None):
    """Живая запись резерва вне замка токена; busy (истёкший-под-мутацией)
    считается живым. None — нет/мёртв/чужой вид."""
    try:
        path = _reservation_path(token)
    except ValueError:
        return None
    state, data = _reservation_state(path)
    if state == "dead" or data is None:
        return None
    if kind is not None and data.get("kind") != kind:
        return None
    return data


def _pinned(kind: str, except_token: str | None = None) -> set[int]:
    """Индексы слотов, зажатых живыми резервами вида (наряд lane-slot-reserve).

    Мёртвый (истёкший по TTL или оставшийся от умершего процесса) резерв
    гасится под замком токена с перечиткой (возврат attempt 4); истёкший-под-
    мутацией (busy) считается живым — слот не переиспользуется в окне refresh.
    except_token — token, чей слот зажатым не считается (свой --claim).
    """
    out: set[int] = set()
    try:
        candidates = sorted(_reservations_dir().glob("*.json"))
    except OSError:
        return out
    for path in candidates:
        state, data = _reservation_state(path)
        if state == "dead" or data is None:
            continue
        if data.get("kind") != kind:
            continue
        if except_token is not None and path.stem == except_token:
            continue
        index = data.get("slot")
        if isinstance(index, int) and 0 <= index < SLOTS[kind]:
            out.add(index)
    return out


def _reservations(kind: str) -> list[dict]:
    """Живые резервы вида для status; мёртвые гасятся под замком токена."""
    out = []
    try:
        candidates = sorted(_reservations_dir().glob("*.json"))
    except OSError:
        return out
    for path in candidates:
        state, data = _reservation_state(path)
        if state == "dead" or data is None or data.get("kind") != kind:
            continue
        data["token"] = path.stem
        try:
            data["left_sec"] = max(0, int(data["expires"] - time.time()))
        except (KeyError, TypeError):
            pass
        out.append(data)
    return out


def _drop_dead_record(kind: str, index: int) -> None:
    """Чистка записи умершего держателя только под неблокирующим замком её слота, с повторным
    чтением: читатель без замка мог увидеть старую запись, а слот уже занял новый держатель
    и записал свою. Замок занят — запись не трогаем."""
    try:
        fd = os.open(_slot_path(kind, index), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        data = _read_record(kind, index)
        if data is None:
            return
        pid = data.get("pid")
        if isinstance(pid, int) and _alive(pid) and not data.get("cleanup_pending"):
            return  # запись уже другая и живая
        state = _record_group_state(data, kind, index)
        if state is None or state.status == "empty":
            _holder_path(kind, index).unlink(missing_ok=True)
    finally:
        os.close(fd)  # закрытие снимает и пробный замок


def _read_regular_text(path: Path) -> str:
    """Текст обычного файла. Открытие без блокировки и проверка типа: FIFO или устройство на месте
    записи держателя не подвешивают чтение (OSError, как для отсутствующего файла)."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"не обычный файл: {path.name}")
        chunks = []  # без os.dup: лишний дескриптор под замками может не найтись (EMFILE)
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _started_stamp(started) -> float | None:
    """Секунды эпохи по полю started. Пишется как %Y-%m-%dT%H:%M:%S%z: смещение пояса
    учитывается; старые записи без смещения — по местному времени. Не разбирается — None."""
    if not isinstance(started, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:[+-]\d{4})?)?", started):
        return None  # мусор после времени — не «местное время», а неизвестный возраст
    try:
        stamp = time.mktime(time.strptime(started[:19], "%Y-%m-%dT%H:%M:%S") if len(started) >= 19
                            else time.strptime(started, "%Y-%m-%dT%H:%M"))
        tail = started[19:]
        if tail:
            # время с поясом: секунды эпохи без поправок местного пояса
            parsed = time.strptime(started[:19] + tail, "%Y-%m-%dT%H:%M:%S%z")
            stamp = calendar.timegm(parsed) - parsed.tm_gmtoff
        return float(stamp)
    except (ValueError, OverflowError):
        return None


def _started_age(started) -> int | None:
    """Возраст записи в секундах по полю started; не разбирается — None."""
    stamp = _started_stamp(started)
    if stamp is None:
        return None
    try:
        return max(0, int(time.time() - stamp))
    except (ValueError, OverflowError):
        return None


def _read_holder(kind: str, index: int):
    """Запись держателя или None (пустой слот; мёртвая запись чистится)."""
    path = _holder_path(kind, index)
    try:
        data = json.loads(_read_regular_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None  # битая запись (JSON null, список): читатели статуса не падают, занятость решает flock
    age = _started_age(data.get("started"))
    if age is None:
        data.pop("age_sec", None)  # возраст только вычисленный: started нет или не разбирается
    else:
        data["age_sec"] = age
    pid = data.get("pid")
    dead = not isinstance(pid, int) or not _alive(pid)
    if dead or data.get("cleanup_pending"):
        state = _record_group_state(data, kind, index)
        if state is not None and state.status != "empty":
            # держатель мёртв либо не смог дочистить: группа жива или неизвестно — слот занят
            data.update(orphan=True, group_status=state.status, group_why=state.why)
            return data
        if dead:
            _drop_dead_record(kind, index)
        return None
    return data


def _waiters(kind: str) -> list[dict]:
    """Живые ждущие вида. Записи, исчезнувшие между glob и чтением (гонка со
    стартовавшим или умершим процессом), молча пропускаем: status обязан
    отвечать кодом 0 всегда. Порядок — место в очереди: время брони
    (queue_since), у записей без брони — время прихода (mtime)."""
    entries = []
    wdir = _waiters_dir(kind)
    for path in sorted(wdir.glob("*.json")):
        try:
            data = json.loads(_read_regular_text(path))
            started = path.stat().st_mtime
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            continue
        if not isinstance(data, dict) or not _waiter_alive(data):
            path.unlink(missing_ok=True)
            continue
        arrival = data.get("arrival")
        if isinstance(arrival, float) and 0 < arrival <= started:
            started = arrival
        data["waited_sec"] = int(time.time() - started)
        entries.append((_queue_since(path, data), data))
    return [data for _position, data in sorted(entries, key=lambda item: item[0])]


def _free_slots(kind: str, skip=(), verify_pins: str | None = None):
    """Пытается занять любой слот вида; возвращает (fd, index) или (None, занято).

    skip — индексы, которые не предлагаются: зажаты живыми резервами
    (наряд lane-slot-reserve) — без токена резерв виден как занятый слот.
    verify_pins — перепроверка резерва ПОД замком слота (возврат attempt 1,
    P1-1: срез _pinned до flock устаревает, пока шли к замку): "" — tokenless
    (любой пин бракует слот), token claim'а — чужие пины; None — не проверять.
    Запись резерва тоже идёт под flock слота, поэтому проверка под тем же
    замком сериализована с ней — окна гонки нет.
    """
    for index in range(SLOTS[kind]):
        if index in skip:
            continue
        path = _slot_path(kind, index)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            continue  # замок не открыть (чужой владелец): слот считаем занятым
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        if verify_pins is not None and index in _pinned(kind, except_token=verify_pins or None):
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            continue
        if not _reap_orphan(kind, index):  # сиротская группа не гаснет — слот занят
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            continue
        return fd, index
    return None, None


def free_slots(kind: str, except_index: int | None = None) -> int:
    """Сколько слотов вида свободно для нового держателя (замки не держит).

    Зажатые живыми резервами слоты не считаются: они обещаны своим
    резервам (наряд lane-slot-reserve). except_index — индекс, замок
    которого уже держит вызывающий (reserve считает свой слот сам).
    """
    skip = _pinned(kind)
    free = 0
    for index in range(SLOTS[kind]):
        if index == except_index or index in skip:
            continue
        path = _slot_path(kind, index)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            continue  # замок не открыть (чужой владелец): слот считаем занятым
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        if _slot_blocked_by_group(kind, index):
            continue  # замок свободен, но группа держателя не подтверждена пустой
        free += 1
    return free


def _slot_refusal(kind: str) -> str:
    """Одна строка «N/M занято, резервов R, ждут W: …» — отказ резерва (rc 3)."""
    held = sum(1 for index in range(SLOTS[kind])
               if _read_holder(kind, index) is not None)
    waiting = _waiters(kind)
    detail = "; ".join(f"pid {w['pid']} — {w['cmd']}" for w in waiting[:2]) \
        or "свободного слота нет"
    return (
        f"{held}/{SLOTS[kind]} занято, резервов {len(_pinned(kind))}, "
        f"ждут {len(waiting)}: {detail}"
    )


def reserve_slot(kind: str, owner: str, ttl_s: float = 600.0,
                 supervisor_pid: int | None = None) -> tuple[str | None, str | None]:
    """Неблокирующе резервирует свободный слот вида; (token, None) или (None, отказ).

    Наряд lane-slot-reserve (владелец 07.10): слот проверяется и резервируется
    ДО подъёма полосы, чтобы его не заняли, пока полоса поднимается. Слот под
    резерв выбирается и пишется под flock самого слота — той же сериализацией,
    что очередь и счёт свободных, без новой точки: гонка двух reserve при
    одном свободном слоте даёт ровно один резерв. Ждущие в очереди старше
    резерва («свободные − резервы − ждущие > 0»), поэтому при занятом слоте,
    который уже кто-то ждёт, резерв не выдаётся. Мёртвый резерв гаснет сам —
    по TTL или смерти наблюдателя (supervisor_pid: для lane up это его
    собственный процесс; CLI ставит родителя, чтобы резерв переживал выход
    самой команды reserve); отказ подъёма делает release.
    """
    if kind not in SLOTS:
        raise ValueError(f"неизвестный вид {kind!r}; есть {', '.join(KINDS)}")
    fd, index = _free_slots(kind, skip=_pinned(kind), verify_pins="")
    if fd is None:
        return None, _slot_refusal(kind)
    try:
        if len(_waiters(kind)) >= 1 + free_slots(kind, except_index=index):
            return None, _slot_refusal(kind)
        token = uuid.uuid4().hex
        # Запись резерва — под замком слота И замком токена (порядок
        # «слот → резерв» единый с consume): замок токена не строго обязателен
        # для свежего token, но протокол мутаций один.
        with _reservation_guard(token) as path:
            _write_json(path, {
                "kind": kind,
                "owner": owner,
                "slot": index,
                "pid": supervisor_pid if supervisor_pid is not None else os.getpid(),
                "expires": time.time() + ttl_s,
                "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            })
        return token, None
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def release_reservation(token: str) -> bool:
    """Снимает резерв по token под замком токена; True — был, False — уже нет."""
    try:
        with _reservation_guard(token) as path:
            existed = path.exists()
            path.unlink(missing_ok=True)
            return existed
    except ValueError:
        raise


def _consume_reservation(token: str, kind: str) -> bool:
    """Погашает ЖИВОЙ резерв в момент занятия слота (возврат attempt 1, P1-2).

    Под замком токена: перечитка актуальной записи — refresh из другого
    процесса, вклинившийся в окно, не воскрешает погашенный резерв (возврат
    attempt 3). False — токен мёртв или исчез: слот не наш.
    """
    try:
        with _reservation_guard(token):
            if _live_locked(_reservation_path(token), kind) is None:
                return False
            try:
                _reservation_path(token).unlink()
            except OSError:
                return False
            return True
    except ValueError:
        return False


@contextmanager
def _reservation_guard(token: str):
    """Единый протокол мутаций резерва (возврат attempt 3, P1).

    refresh/release/consume сериализуются flock'ом <token>.lock: без замка
    release, вклинившийся между чтением и записью refresh, удалял резерв,
    а продолжившаяся запись refresh его воскрешала (замер вердикта: claim
    rc=0 по снятому токену). Внутри замка — перечитка АКТУАЛЬНОЙ записи.
    Порядок замков всюду «слот → резерв» (reserve_slot и consume держат
    слот-замок), обратного пути нет — дедлок невозможен.
    """
    path = _reservation_path(token)
    lock = path.with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def refresh_reservation(token: str, ttl_s: float = 600.0,
                        kind: str | None = None) -> bool:
    """Продлевает TTL ЖИВОГО резерва (возврат attempt 2, P1: keep-alive).

    Живой супервайзер не даёт резерву истечь до claim'а: память может ждать
    дольше TTL (memory_gate ждёт без лимита), и тогда claim вернул бы rc 3
    после уже созданных дерева и панели. Под замком токена: перечитывается
    актуальная запись, поэтому release/consume, вклинившиеся в окно, не
    воскрешаются записью (возврат attempt 3). Продление не даёт новых прав:
    мёртвый резерв не воскрешается. False — резерва нет/мёртв/чужой вид.
    """
    try:
        with _reservation_guard(token) as path:
            data = _live_locked(path, kind)  # строгая перечитка под замком
            if data is None:
                return False
            data = dict(data)
            data["expires"] = time.time() + ttl_s
            data["refreshed"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            _write_json(path, data)
            return True
    except (OSError, ValueError):
        return False


# --- Планирование тяжёлой работы: бронь заранее (наряд load-plan) ---------------
#
# Будущая тяжёлая работа записывается заранее и стартует в порядке брони, а не
# по приходу в очередь. Хранилище — тот же каталог состояния (SLOT_DIR/plans),
# не новая база: запись — JSON-файл с token-именем, как резервы. Порядок брони —
# время её создания; синхронизация из фактов очереди (queue_facts/queue_rank)
# создаёт записи в порядке ранга, поэтому порядок сохраняется и там.

PLAN_KINDS = ("tests", "cpu", "gh")
PLAN_HISTORY_NAME = "history.jsonl"
PLAN_SCHEDULE_LINES = 15


def _plans_dir() -> Path:
    return SLOT_DIR / "plans"


def _plan_path(token: str) -> Path:
    """Путь брони по token; чужой формат token — ValueError (это имя файла)."""
    if not _RESERVATION_TOKEN_RE.fullmatch(token):
        raise ValueError(f"небезопасный token брони: {token!r}")
    return _plans_dir() / f"{token}.json"


@contextmanager
def _plans_lock():
    """Замок мутаций брони (add/sync/used/done): один писатель на каталог.
    Внутри замка вложенный _plans_lock запрещён (flock второго fd того же
    файла ждёт сам себя): внутренние писатели замок не берут."""
    directory = _plans_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_plan(token: str):
    try:
        data = json.loads(_read_regular_text(_plan_path(token)))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _all_plans() -> list[dict]:
    """Все записи брони (расписание и дедупликация sync); битые пропускаются."""
    out = []
    try:
        paths = sorted(_plans_dir().glob("*.json"))
    except OSError:
        return out
    for path in paths:
        try:
            data = json.loads(_read_regular_text(path))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data.setdefault("id", path.stem)
            out.append(data)
    return out


def _plan_write_new(kind: str, owner: str, repo: str = "", task_id: str | None = None,
                    estimate_s: float | None = None, gh_requests: int | None = None,
                    queue_key: str | None = None, auto: bool = False) -> dict:
    """Новая запись брони; вызывается под _plans_lock (или из plan_add)."""
    if kind not in PLAN_KINDS:
        raise ValueError(f"неизвестный вид ресурса {kind!r}; есть {', '.join(PLAN_KINDS)}")
    if not owner or not str(owner).strip():
        raise ValueError("бронь требует владельца (--owner)")
    if estimate_s is not None and not _valid_runtime(estimate_s):
        raise ValueError("оценка длительности — положительное число секунд")
    if gh_requests is not None and (not isinstance(gh_requests, int)
                                    or isinstance(gh_requests, bool) or gh_requests < 0):
        raise ValueError("число запросов GitHub — неотрицательное целое")
    token = uuid.uuid4().hex
    record = {"schema": 1, "id": token, "kind": kind,
              "owner": _shown(str(owner).strip()), "state": "waiting",
              "created": time.time()}
    if repo:
        record["repo"] = _shown(str(repo).strip(), 80)
    if task_id:
        record["task_id"] = _shown(str(task_id).strip(), 80)
    if estimate_s is not None:
        record["estimate_s"] = estimate_s
    if gh_requests is not None:
        record["gh_requests"] = gh_requests
    if queue_key:
        record["queue_key"] = _shown(str(queue_key), 160)
    if auto:
        record["auto"] = True
    _write_json(_plan_path(token), record)
    return record


def plan_add(kind: str, owner: str, **fields) -> dict:
    """Записывает бронь будущей тяжёлой работы; порядок — время создания."""
    with _plans_lock():
        return _plan_write_new(kind, owner, **fields)


def _plan_dead(plan: dict) -> bool:
    """Мёртвая ли ждущая бронь: владелец-запуск записан и не жив.

    Живость владельца проверяется тем же способом, что и живость ждущих
    очереди (_waiter_alive по pid, boot_id и starttime): оборванный в
    ожидании запуск гасит свою бронь — она не висит в расписании и не
    держит очередь. Ручные брони plan add без запуска-владельца (поля pid
    нет) живут как раньше: срока у брони в коде нет."""
    return plan.get("pid") is not None and not _waiter_alive(plan)


def _plan_bind_runner(token: str) -> bool:
    """Привязать владельца к ждущей броне: pid, boot_id и starttime запуска.

    Пишется под замком планов при старте по брони (run --plan и авто-бронь
    CI). False — у ждущей брони уже есть живой владелец: второй запуск с тем
    же token не перепривязывает её на себя и отклоняется вызывающим кодом
    (замечание проверяющего: молчаливая перепривязка прятала живого владельца,
    а его бронь считалась мёртвой). Мёртвый владелец или его отсутствие —
    не препятствие, привязывается вызвавший. Прочие неудачи — не гейт: без
    привязки бронь живёт как ручная."""
    fields = _read_stat_fields(os.getpid())
    boot = _boot_id()
    try:
        with _plans_lock():
            plan = _read_plan(token)
            if plan is None or plan.get("state") != "waiting":
                return True
            if plan.get("pid") is not None and plan["pid"] != os.getpid() \
                    and _waiter_alive(plan):
                return False
            plan["pid"] = os.getpid()
            if fields is not None and boot is not None:
                plan["boot_id"] = boot
                plan["pid_start"] = int(fields[_STARTTIME_IDX])
            _write_json(_plan_path(token), plan)
            return True
    except (OSError, IndexError, ValueError):
        return True


def _plan_history_path() -> Path:
    return _plans_dir() / PLAN_HISTORY_NAME


def _plan_history_append_locked(kind: str, estimate_s, actual_s: float) -> None:
    """Строка истории завершённой брони (под _plans_lock): вид, заявка, факт."""
    with _plan_history_path().open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(
            {"kind": kind, "estimate_s": estimate_s,
             "actual_s": round(actual_s, 1), "at": time.time()},
            ensure_ascii=False) + "\n")


def _plan_history_append(kind: str, estimate_s, actual_s: float) -> None:
    try:
        with _plans_lock():
            _plan_history_append_locked(kind, estimate_s, actual_s)
    except OSError:
        pass  # история питает только оценку расписания, не гейт


def _plan_history_median(kind: str) -> float | None:
    """Медиана фактических длительностей вида по истории завершённых броней."""
    try:
        lines = _plan_history_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    values = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        actual = data.get("actual_s")
        if data.get("kind") == kind and isinstance(actual, (int, float)) \
                and not isinstance(actual, bool) and actual > 0:
            values.append(float(actual))
    if not values:
        return None
    values.sort()
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def _plan_for_run(token: str, kind: str):
    """Бронь под старт: живая, ждущая и того же вида; иначе None с причиной в stderr."""
    try:
        _plan_path(token)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    plan = _read_plan(token)
    if plan is None:
        print(f"error: брони {token} нет; создайте: hw-permit plan add", file=sys.stderr)
        return None
    if plan.get("kind") != kind:
        print(f"error: бронь {token} вида {plan.get('kind')!r}, а запуск вида {kind!r}",
              file=sys.stderr)
        return None
    if plan.get("state") != "waiting":
        print(f"error: бронь {token} уже не ждёт (состояние {plan.get('state')!r}); "
              "нужна новая: hw-permit plan add", file=sys.stderr)
        return None
    if _plan_dead(plan):
        print(f"error: бронь {token} умерла вместе с владельцем "
              f"(pid {plan.get('pid')}); нужна новая: hw-permit plan add", file=sys.stderr)
        return None
    return plan


def _am_plan_owner(plan: dict) -> bool:
    """Вызывающий процесс — владелец брони: тот же pid, а при записанных
    полях (boot_id, pid_start) — та же загрузка системы и тот же starttime."""
    if plan.get("pid") != os.getpid():
        return False
    start, boot = plan.get("pid_start"), plan.get("boot_id")
    if not isinstance(start, int) or isinstance(start, bool) or not isinstance(boot, str):
        return True  # записан только pid: точнее подтвердить нечем
    now_boot = _boot_id()
    if now_boot is None or now_boot != boot:
        return False
    try:
        fields = _read_stat_fields(os.getpid())
        return fields is not None and int(fields[_STARTTIME_IDX]) == start
    except (OSError, IndexError, ValueError):
        return False


def _mark_plan_used(token: str) -> bool:
    """Бронь занята (атомарно под замком планов): слот получен, работа пошла.

    True — этот вызов перевёл waiting→used; False — бронь уже занята другим
    запуском, исчезла или её владельцем записан другой запуск: живой владелец
    у брони один, чужая пометка не ставится (возврат P2: один token — один
    запуск, проигравший конкурентный старт отклоняется, а не молча
    пропускается). Ручные брони без владельца помечаются как раньше.
    """
    with _plans_lock():
        plan = _read_plan(token)
        if plan is None or plan.get("state") != "waiting":
            return False
        if plan.get("pid") is not None and not _am_plan_owner(plan):
            return False
        plan["state"] = "used"
        plan["used_at"] = time.time()
        _write_json(_plan_path(token), plan)
        return True


def _plan_done(token: str, actual_s: float) -> None:
    """Бронь завершена: состояние done и строка истории длительностей."""
    try:
        with _plans_lock():
            plan = _read_plan(token)
            if plan is None:
                return
            plan["state"] = "done"
            plan["done_at"] = time.time()
            _write_json(_plan_path(token), plan)
            _plan_history_append_locked(plan.get("kind"), plan.get("estimate_s"), actual_s)
    except OSError:
        pass


def _ci_entry() -> bool:
    """Путь CI: тот же признак, что в приоритете очереди (п.13)."""
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def _wait_here(kind: str, cmd: list[str], urgent: bool = False,
               plan: dict | None = None, queue_class: str | None = None,
               short_test: bool = False) -> Path:
    wdir = _waiters_dir(kind)
    wdir.mkdir(parents=True, exist_ok=True)
    path = wdir / f"{os.getpid()}.json"
    ident = {}
    fields = _read_stat_fields(os.getpid())
    boot = _boot_id()
    if fields is not None and boot is not None:  # необязательные поля: старый код их не замечает
        ident = {"boot_id": boot, "pid_start": int(fields[_STARTTIME_IDX])}
    need = _urgent_need_mb() if urgent else (_my_reserve_mb() if kind == "tests" else 0)
    if need:  # необязательное поле: старый код его не замечает, у старых записей его нет
        ident["need_mb"] = need
    if urgent:  # priority=ci: старый код читает ждущего как обычного CI-ждущего
        ident["urgent"] = True
    if short_test:
        ident["short_test"] = True
    if queue_class is not None:
        ident["queue_class"] = queue_class
    if plan is not None:
        # наряд load-plan: место в очереди — по времени создания брони, а не по
        # приходу в очередь; необязательные поля, старый код их не замечает
        ident["queue_since"] = plan["created"]
        ident["plan"] = plan["id"]
    _write_json(path, _record(cmd=" ".join(cmd), kind=kind,
                              priority="ci" if urgent else _my_priority(), **ident))
    return path


def _waiter_identity(data: dict) -> bool | None:
    """Идентичность ждущего: True подтверждена (boot_id и starttime совпали с /proc),
    False — процесса нет или это другой процесс с тем же pid, None — подтвердить нечем
    (запись старого кода без полей, поля неверного типа, нечитаемые /proc или boot_id)."""
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or not _alive(pid):
        return False
    start, boot = data.get("pid_start"), data.get("boot_id")
    if not isinstance(start, int) or isinstance(start, bool) or not isinstance(boot, str):
        return None
    now_boot = _boot_id()
    if now_boot is None:
        return None
    if now_boot != boot:
        return False
    try:
        fields = _read_stat_fields(pid)
        return None if fields is None else int(fields[_STARTTIME_IDX]) == start
    except (OSError, IndexError, ValueError):
        return None


def _waiter_alive(data: dict) -> bool:
    """Жив ли ждущий: не опровергнут. Неподтверждаемую запись вслепую не убираем."""
    return _waiter_identity(data) is not False


QUEUE_CLASSES = ("store", "ready", "agent", "night")
QUEUE_ALIASES = {"urgent": "store", "ci": "ready", "local": "agent"}


def _waiter_priority(data: dict) -> str:
    value = data.get("priority")
    return value if value in ("ci", "local") else "local"


def _aged_test(data: dict) -> bool:
    until = data.get("ready_until")
    return (data.get("kind") == "tests" and data.get("priority") == "local"
            and "queue_class" not in data and "queue_since" not in data
            and isinstance(until, float) and time.monotonic() < until)


def _queue_class(data: dict) -> str:
    if _urgent_of(data):
        return "store"
    if _aged_test(data):
        return "ready"
    value = data.get("queue_class", data.get("priority"))
    return QUEUE_ALIASES.get(value, value if value in QUEUE_CLASSES else "agent")


def queue_place(wait_min: float, spend_usd: float) -> str:
    """Место для ожидающей проверки; время и расход передаёт вызывающий."""
    try:
        from orchestration.ci_decision import decide
    except ModuleNotFoundError:
        from ci_decision import decide
    return decide([], None, 12, wait_min, spend_usd, "push")["place"]


def _slot_lock_held(kind: str, index: int) -> bool:
    """Удержан ли замок слота кем-то прямо сейчас (проба без ожидания)."""
    try:
        fd = os.open(_slot_path(kind, index), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return True  # чужой замок не открыть (права): консервативно считаем занятым
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        return False
    finally:
        os.close(fd)  # закрытие снимает и пробный замок


def _live_holders(kind: str, skip_index: int | None = None) -> list[dict]:
    """Действующие держатели вида для лимита репозитория.

    Запись считается держателем, только если замок её слота реально удержан либо за
    ней осталась не подтверждённая пустой группа (сирота: _read_holder помечает orphan).
    Живой pid при свободном замке без сироты — переиспользованный номер процесса, запись
    устарела и слот не занимает.
    """
    out = []
    for index in range(SLOTS[kind]):
        if index == skip_index:
            continue
        holder = _read_holder(kind, index)
        if not holder:
            continue
        holder = dict(holder, slot=index)  # индекс надёжнее поля записи
        if holder.get("orphan") or _slot_lock_held(kind, index):
            out.append(holder)
            continue
        # замок свободен, а pid держателя мог достаться чужому процессу: группа или
        # лист cgroup, оставшиеся за записью, не подтверждены пустыми, значит слот занят
        state = _record_group_state(holder, kind, index)
        if state is not None and state.status != "empty":
            out.append(dict(holder, orphan=True, group_status=state.status, group_why=state.why))
    return out


def _reap_blocking_orphans(kind: str, index: int) -> bool:
    """Отказ допуска из-за сироты: пробуем очистить её слот под неблокирующим замком слота.

    _free_slots чистит только выбранный слот, а сирота может лежать в старшем. Занятый замок
    это следующий круг ожидания; не доказанная пустота слот не освобождает (_reap_orphan).
    """
    freed = False
    repo, run = _my_repo_run()
    for holder in _live_holders(kind, skip_index=index):
        slot = holder.get("slot")
        if not holder.get("orphan") or not isinstance(slot, int) or not 0 <= slot < SLOTS[kind]:
            continue
        if _repo_of(holder) != repo or _run_of(holder) == run:
            continue
        try:
            fd = os.open(_slot_path(kind, slot), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        try:
            freed = _reap_orphan(kind, slot) or freed
        except OSError:
            pass
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return freed


def _repo_blocked(repo: str, run: str, holders: list[dict]) -> bool:
    """При чужом run лимит считает всех держателей repo, кроме urgent."""
    if not repo:
        return False
    same = [h for h in holders if _repo_of(h) == repo and not _urgent_of(h)]
    return len(same) >= REPO_LIMIT and any(_run_of(h) != run for h in same)


def _fresh_available_mb(kind: str, upper_mb: int | None = None) -> int:
    """MemAvailable прямо сейчас, МБ; не больше переданного ранее значения; не измерено — 0."""
    try:
        res = resources(kind)
        now = int(res["available_mib"] if "available_mib" in res else res["available_mb"])
    except Exception:
        return 0
    return now if upper_mb is None else min(now, upper_mb)


_STABLE_MB = 128  # допуск согласованности двух замеров (МиБ): внутри него ошибка не больше допуска


def _page_churn() -> int | None:
    """Монотонный счётчик страниц, выделенных и освобождённых в системе (/proc/vmstat); нет — None.

    Одинаковые замеры потребления и свободной памяти не доказывают покоя: память могла быть
    освобождена перед каждым чтением MemAvailable и занята снова. Счётчик только растёт и
    выдаёт такую работу независимо от значений замеров.
    """
    try:
        total = 0
        for line in Path(f"{_PROC_ROOT}/vmstat").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition(" ")
            if name == "pgfree" or name.startswith("pgalloc_"):
                total += int(value)
        return total
    except (OSError, ValueError):
        return None


def _consistent_room(kind: str, holders: list[dict], upper_mb: int | None = None) -> tuple[int, int]:
    """(свободно, обещано держателями) из согласованных замеров, МиБ.

    Замеры идут в порядке: потребление держателей, свободная память, потребление, свободная
    память. Потребление засчитывается (берётся меньшее) только при подтверждённом снимке:
    оба замера держателя и оба замера свободной памяти различаются не больше допуска И
    счётчик выделенных/освобождённых страниц системы за всё время замеров вырос не больше
    допуска. Равенство самих замеров подтверждением не служит. Нет подтверждения (счётчик
    не читается, оброс больше допуска) -- резерв учитывается целиком, свободной берётся
    меньшая из двух величин.
    """
    churn0 = _page_churn()
    before = _reserve_currents(holders)
    free0 = _fresh_available_mb(kind, upper_mb)
    after = _reserve_currents(holders)
    free1 = _fresh_available_mb(kind, upper_mb)
    churn1 = _page_churn()
    calm = churn0 is not None and churn1 is not None and 0 <= churn1 - churn0 <= _STABLE_MB * 256
    stable = calm and abs(free0 - free1) <= _STABLE_MB and all(abs(a - b) <= _STABLE_MB for a, b in zip(before, after))
    currents = [min(a, b) for a, b in zip(before, after)] if stable else [0] * len(holders)
    # допущенный оброс страниц мог исказить замеры (освободили и заняли снова): его объём
    # (страниц/256 = МиБ, верхняя граница ошибки) вычитается из доступного, пока резерв засчитан
    slack = -(-(churn1 - churn0) // 256) if stable and any(currents) else 0
    return min(free0, free1) - slack, _reserve_outstanding(holders, currents)


# Причины отказа допуска под замком вида — для строки ожидания (#1144).
REFUSED_LOCK = "замок допуска занят"
REFUSED_URGENT_BUSY = "срочный прогон уже идёт"
REFUSED_URGENT_AHEAD = "впереди срочный прогон"
REFUSED_REPO_LIMIT = "лимит репозитория"
REFUSED_RESERVE = "резерв памяти"


@contextmanager
def _repo_admission(kind: str, index: int, need_mb: int = 0, free_mb: int | None = None,
                    urgent: bool = False, waiter: Path | None = None,
                    refused: list[str] | None = None):
    """Допуск по лимиту репозитория, атомарно с записью держателя.

    refused — список вызывающего: при отказе сюда пишется его причина (#1144).

    Короткий замок вида сериализует «проверил чужих держателей» и «записал
    себя»: иначе два прогона одного репозитория на разных слотах прошли бы
    проверку одновременно. Замок берётся без ожидания: зависший держатель замка
    не обходит timeout_s. Выдаёт False, если слот брать нельзя (или замок занят).
    Б2: тот же замок защищает учёт резерва памяти: free_mb минус сумма
    (резерв минус текущее) держателей должно быть не меньше need_mb.
    Urgent не проверяет лимит репозитория и допускается только один.
    """
    repo, run = _my_repo_run()
    if kind not in REPO_LIMITED_KINDS or (not repo and need_mb <= 0 and not urgent and waiter is None):
        yield True
        return
    SLOT_DIR.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(SLOT_DIR / f"{kind}.admission", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if refused is not None:
                refused.append(REFUSED_LOCK)
            yield False  # замок занят: не ждём под замком слота, вернёмся в цикл с проверкой срока
            return
        holders = _live_holders(kind, skip_index=index)
        reason = None
        if urgent:
            reason = REFUSED_URGENT_BUSY if any(_urgent_of(h) for h in holders) else None
        elif _repo_blocked(repo, run, holders):
            reason = REFUSED_REPO_LIMIT
        if reason is None and not urgent and waiter is not None and _ci_admissible(kind, waiter, urgent_only=True):
            reason = REFUSED_URGENT_AHEAD
        if reason is None and need_mb > 0:
            free_now, outstanding = _consistent_room(kind, holders, free_mb)
            if free_now - outstanding < need_mb:
                reason = REFUSED_RESERVE
        if reason is not None and refused is not None:
            refused.append(reason)
        yield reason is None
    finally:
        os.close(lock_fd)  # закрытие снимает flock


def _ci_waiting(kind: str, my_path: Path) -> bool:
    """Живой CI-ждущий кроме меня (п.13): локальный уступает ему слот (виды без лимита репозитория)."""
    for path in _waiters_dir(kind).glob("*.json"):
        if path == my_path:
            continue
        try:
            data = json.loads(_read_regular_text(path))
        except (OSError, ValueError):
            continue
        if (data.get("queue_class") not in QUEUE_CLASSES
                and _waiter_priority(data) == "ci" and _waiter_alive(data)):
            return True
    return False


def _need_of(data: dict) -> int:
    """Потребность памяти из записи ждущего (МиБ); старая запись и мусор дают 0."""
    value = data.get("need_mb")
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= _RESERVE_MAX_MB:
        return value
    return 0


def _waiter_admissible(data: dict, holders: list[dict], room: int | None) -> bool:
    if _urgent_of(data):
        if any(_urgent_of(holder) for holder in holders):
            return False
    elif _repo_blocked(_repo_of(data), _run_of(data), holders):
        return False
    need = _need_of(data)
    return not need or room is None or room >= need


def _ci_admissible(kind: str, my_path: Path, urgent_only: bool = False,
                   serialize_ci: bool = False) -> int:
    """Сколько CI-ждущих кроме меня с подтверждённой идентичностью реально можно пустить (п.4).

    Ждущий, упёршийся в лимит своего репозитория, не считается.
    Выбранные ждущие учитываются как будущие держатели.
    """
    holders = _live_holders(kind)
    entries = []
    for path in _waiters_dir(kind).glob("*.json"):
        if path == my_path:
            continue
        try:
            data = json.loads(_read_regular_text(path))
            mtime = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        # уступаем только ждущему с подтверждённой идентичностью: уступка лишь приоритет,
        # CI получит слот и в своей очереди, а старая или повреждённая запись не повод
        if (_waiter_priority(data) == "ci" and _waiter_identity(data) is True
                and (_urgent_of(data) if urgent_only else data.get("queue_class") not in QUEUE_CLASSES)):
            entries.append((mtime, data))
    prospective = list(holders)
    count = 0
    room = None  # свободная память минус обещанное; считается, только если кто-то назвал потребность
    for _, data in sorted(entries, key=lambda e: (not _urgent_of(e[1]), e[0])):
        # Pressure-blocked waiters cannot use another slot. Do not reserve it
        # at the expense of local work that can still run within its limits.
        if (serialize_ci and not _urgent_of(data) and not data.get("plan")
                and any(h.get("priority") == "ci" for h in prospective)):
            continue
        need = _need_of(data)
        if need and room is None:
            free_now, outstanding = _consistent_room(kind, holders)
            room = free_now - outstanding
        if not _waiter_admissible(data, prospective, room):
            continue
        if need:
            room -= need
        prospective.append(data)
        count += 1
    return count


def _reserve_note(kind: str, index: int, need_mb: int, free_mb) -> str:
    """Подсказка ожидания: нужный резерв, свободно, обещано другими (только текст)."""
    if (free_mb or 0) - _reserve_outstanding(_live_holders(kind, skip_index=index)) >= need_mb:
        return ""  # ждём не из-за резерва
    promised = _reserve_outstanding(_live_holders(kind, skip_index=index))
    return f"; резерв: нужно {need_mb} МБ, свободно {free_mb} МБ, обещано держателями {promised} МБ"


def _queue_since(path: Path, data: dict) -> float:
    """Место в очереди: время создания брони (queue_since), у записей без
    брони и старых записей — время прихода (mtime); недоступное — бесконечность."""
    value = data.get("queue_since", data.get("arrival"))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    try:
        return path.stat().st_mtime
    except OSError:
        return float("inf")


SHORT_TEST_SECONDS = 120
LOCAL_FAIR_WAIT_SECONDS = 120
TURN_LEASE_SECONDS = 10


def _refresh_test_turn(path: Path, ready: bool) -> bool:
    """Join ordinary CI in arrival order, only while eligible and polling."""
    try:
        data = json.loads(_read_regular_text(path))
        if _waiter_identity(data) is not True:
            return False
        if not ready and "ready_until" not in data:
            return False
        data.setdefault("arrival", path.stat().st_mtime)
        if ready:
            now = time.monotonic()
            if _aged_test(data) and data["ready_until"] - now > TURN_LEASE_SECONDS / 2:
                return True
            data["ready_until"] = float(now + TURN_LEASE_SECONDS)
        else:
            data.pop("ready_until", None)
        _write_json(path, data)
        return ready
    except (OSError, ValueError):
        return False


def _short_test(kind: str, data: dict) -> bool:
    return (kind == "tests" and data.get("short_test") is True
            and _queue_class(data) == "agent" and "queue_since" not in data)


def _ahead(kind: str, my_path: Path, explicit_only: bool = False, *,
           serialize_ci: bool = False, skip_index: int | None = None) -> int:
    """Сколько ЖИВЫХ ждущих стоят в очереди раньше меня.
    Порядок (п.13): приоритет, потом время; у ждущих с бронью время — время
    создания брони (наряд load-plan), у остальных — время прихода (mtime).
    Мёртвая запись с более ранним временем не считается впереди: живость — по pid.
    """
    try:
        mine_data = json.loads(_read_regular_text(my_path))
        my_class = _queue_class(mine_data)
        mine_urgent = _urgent_of(mine_data)
        mine_since = _queue_since(my_path, mine_data)
    except (OSError, ValueError):
        mine_data = {}
        my_class = _queue_class({"priority": _my_priority()})
        mine_urgent = False
        try:
            mine_since = my_path.stat().st_mtime
        except OSError:
            mine_since = float("inf")
    mine_aged = kind == "tests" and _aged_test(mine_data)
    mine_short = _short_test(kind, mine_data)
    peers = []
    reserved = "queue_since" in mine_data
    holders = _live_holders(kind, skip_index=skip_index) if kind in REPO_LIMITED_KINDS else []
    for path in _waiters_dir(kind).glob("*.json"):
        if path == my_path:
            continue
        try:
            data = json.loads(_read_regular_text(path))
        except (OSError, ValueError):
            continue  # исчезла или повреждена, пока считали — не ждущая
        if not _waiter_alive(data):
            continue  # мёртвая запись — не впереди (status её чистит)
        if (mine_aged and _waiter_priority(data) == "ci" and not _urgent_of(data)
                and not data.get("plan") and data.get("queue_class") not in QUEUE_CLASSES
                and _waiter_identity(data) is not True):
            continue
        if (serialize_ci and _waiter_priority(data) == "ci" and not _urgent_of(data)
                and not data.get("plan")
                and any(h.get("priority") == "ci" for h in holders)):
            continue
        other_class = _queue_class(data)
        if other_class == my_class and "queue_since" in data:
            reserved = True
        other_short = _short_test(kind, data)
        if explicit_only and data.get("queue_class") not in QUEUE_CLASSES and not _aged_test(data):
            if not ((mine_short or other_short) and my_class == other_class):
                continue
        if kind in REPO_LIMITED_KINDS:
            room = None
            if _need_of(data):
                free_now, outstanding = _consistent_room(kind, holders)
                room = free_now - outstanding
            if not _waiter_admissible(data, holders, room):
                continue
        peers.append((other_class, _urgent_of(data), _queue_since(path, data), path.name, other_short))

    # Do not reorder across a live reservation. Use one snapshot for
    # every comparison so three simultaneous waiters cannot form a cycle.
    cutoff = time.time() - SHORT_TEST_SECONDS

    def key(group, urgent, since, name, short):
        # Waiting for two minutes restores FIFO even against earlier bursts.
        promote = short and not reserved and since > cutoff
        return (QUEUE_CLASSES.index(group), not urgent, cutoff if promote else since, since, name)

    mine = key(my_class, mine_urgent, mine_since, my_path.name, mine_short)
    return sum(key(*peer) < mine for peer in peers)


class PermitTimeout(RuntimeError):
    """Ожидание слота/ресурсов превысило timeout_s (наряд svyaz-board-automerge).

    Сообщение называет вид kind, сколько ждали, кто держит слоты и сколько
    живых ждущих впереди — вместо бесконечного молчания.
    """


class PermitCloud(RuntimeError):
    """Вызывающий может отправить ожидающую проверку в облако."""


class ReservationDead(RuntimeError):
    """Резерв --claim истёк или снят, пока ждали ресурсы (возврат attempt 1, P1-2).

    Проверка живости токена один раз перед ожиданием не отменяет claim:
    release/TTL во время ожидания mem_ok=False приводил к занятию слота по
    мёртвому токену. Теперь резерв проверяется и погашается в момент занятия
    слота; мёртвый — слот не занимается, поднимается ReservationDead.
    """


def _slot_holders(kind: str) -> list[str]:
    """Кто держит слоты вида: одна строка на занятый слот (pid, начало команды, возраст)."""
    holders = []
    for slot_index in range(SLOTS[kind]):
        holder = _read_holder(kind, slot_index)
        if holder:
            holders.append(
                f"слот {slot_index}: pid {holder['pid']} "
                f"{' '.join(str(holder.get('cmd')).split())[:60]} "
                f"({holder.get('age_sec', '?')} с)"
            )
    return holders


def _slot_holders_brief(kind: str) -> list[str]:
    """Держатели для строки «жду слот»: номер слота, короткое имя репозитория (есть у CI-заданий,
    иначе «локальная задача») и возраст. Без команды, путей и pid: строка раз в минуту уходит в
    журнал CI, который видят все с доступом к прогону, а слоты общие на все репозитории.
    Только чтение: ни замков слотов, ни уборки мёртвых записей — диагностика не вправе даже на миг
    занять слот, который ждёт другое задание.
    shortcut: держатель — запись с живым pid; переиспользованный pid может показать устаревшую
    запись, а осиротевшая группа с мёртвым pid не показывается; точнее — только с проверкой замка."""
    brief = []
    for slot_index in range(SLOTS[kind]):
        try:
            rec = _read_record(kind, slot_index)
            pid = rec.get("pid") if rec else None
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not _alive(pid):
                continue
            age = _started_age(rec.get("started"))
        except Exception:  # noqa: BLE001 — строка журнала не вправе сорвать допуск
            continue
        repo = rec.get("repo")
        # Только полный owner/repo из безопасных символов (_REPO_OWNER_NAME_RE);
        # иное (путь, не строка) — «локальная задача»
        match = _REPO_OWNER_NAME_RE.fullmatch(repo.strip()) if isinstance(repo, str) else None
        name = match.group(1)[:64] if match else "локальная задача"
        age_text = f"{age} с" if age is not None else "возраст неизвестен"
        brief.append(f"слот {slot_index}: {name}, {age_text}")
    return brief


def _wait_reasons(kind, res, take_slot, fd, load_ok, load_limit,
                  cpu_ok, io_ok, deferred, refused, serialized) -> list[str]:
    """Причины, по которым слот не выдан в этом круге ожидания (#1144).

    Берутся из тех же решений, что выдают слот в acquire (значения и пороги — из
    них же): вторая логика не пишется. Пустой список — все гейты круга пройдены.
    «память» без чисел — блок не по хостовой памяти: подробности (cgroup/unknown)
    уже несёт строка ожидания и сообщение таймаута через _memory_wait_note."""
    why: list[str] = []
    if take_slot and fd is None:
        why.append("слоты заняты")
    if not load_ok and kind not in ("lane", "review"):
        why.append(f"нагрузка {res['load1']:g} выше порога {load_limit:g}")
    if not res["mem_ok"]:
        why.append(f"память {res['available_mb']:g} МБ ниже порога {MIN_AVAILABLE_MB} МБ"
                   if res["available_mb"] < MIN_AVAILABLE_MB else "память")
    if not cpu_ok:
        why.append(f"cpu psi {res['cpu_psi']:g} > {_cpu_psi_limit(kind):g}"
                   if res.get("cpu_psi") is not None else "cpu psi unknown")
    if not io_ok and res.get("io_psi") is not None:
        why.append(f"io psi {res['io_psi']:g} > {MAX_IO_PSI:g}")
    if deferred:
        why.append("очередь впереди")
    if serialized:
        why.append("сериализация")
    if refused:
        why.append(refused)
    return why


def _wait_reason_codes(kind, res, take_slot, fd, skip, load_ok,
                       cpu_ok, io_ok, deferred, refused, serialized,
                       turn_unavailable=False) -> list[str]:
    """Машинные allowlist-коды причин ожидания для waits.jsonl из тех же решений acquire."""
    codes: list[str] = []
    if take_slot and fd is None:
        codes.append("slot_full")
        if skip:
            codes.append("reservation")
    if not load_ok and kind not in ("lane", "review"):
        codes.append("load")
    if not res["mem_ok"]:
        codes.append("host_memory" if res["available_mb"] < MIN_AVAILABLE_MB else "cgroup_memory")
    if not cpu_ok:
        codes.append("cpu_psi")
    if not io_ok:
        codes.append("io_psi")
    if deferred or serialized or turn_unavailable:
        codes.append("priority")
    if refused:
        if refused == REFUSED_REPO_LIMIT:
            codes.append("repo_limit")
        elif refused == REFUSED_RESERVE:
            if "host_memory" not in codes:
                codes.append("host_memory")
        elif refused in (REFUSED_URGENT_BUSY, REFUSED_URGENT_AHEAD):
            if "priority" not in codes:
                codes.append("priority")
        elif refused == REFUSED_LOCK:
            if "slot_full" not in codes:
                codes.append("slot_full")
    return codes


def _scale_reason_secs(reason_counts: dict[str, int], total_rounds: int,
                       waited_s: int) -> dict[str, int] | None:
    """Перевести число кругов по причинам в измеренные секунды (без лишних вызовов monotonic)."""
    if waited_s <= 0 or total_rounds <= 0 or not reason_counts:
        return None
    scaled: dict[str, int] = {}
    for code, count in reason_counts.items():
        if count > 0:
            scaled[code] = max(1, round(count * waited_s / total_rounds))
    return scaled or None


def _arm_wait_signal(handler) -> list[int]:
    """Поставить обработчик на сигналы завершения со штатной реакцией (SIG_DFL).

    Только в главном потоке и только там, где реакции ещё нет: чужой обработчик
    вызывающего не подменяется. Не главный поток (панель в потоке) — пусто,
    поведение прежнее. #1144: ожидание, прерванное сигналом, оставляет строку."""
    armed = []
    if threading.current_thread() is not threading.main_thread():
        return armed
    for signum in (signal.SIGTERM, signal.SIGHUP):
        try:
            if signal.getsignal(signum) == signal.SIG_DFL:
                signal.signal(signum, handler)
                armed.append(signum)
        except (OSError, ValueError, RuntimeError):
            continue
    return armed


def _disarm_wait_signal(signum, handler) -> None:
    """Снять наш обработчик (только наш — чужой не трогаем) — реакция снова штатная."""
    try:
        if signal.getsignal(signum) is handler:
            signal.signal(signum, signal.SIG_DFL)
    except (OSError, ValueError, RuntimeError):
        pass


def acquire(kind: str, cmd: list[str], announce=None, sleep=None, take_slot=True,
            timeout_s: float | None = None, claim_token: str | None = None,
            refresh_s: float = 60.0, urgent: bool = False, plan: dict | None = None,
            queue_class: str | None = None, spend_usd: float | None = None,
            short_test: bool = False):
    """Ждёт слот и ресурсы, держит слот; timeout_s=None — без ограничения времени.

    urgent (только tests): первый в очереди на обычный слот; лимит репозитория
    не проверяется, нужный запас памяти берётся из общего бюджета.

    Возвращает (fd, index); при take_slot=False (наряд mem-reaper п.11: режим
    проверяющего) слот не берётся — только ожидание ресурсов, вернёмся
    (None, None). Раз в ANNOUNCE_SEC печатает причину ожидания.

    timeout_s (наряд svyaz-board-automerge): ожидание, а не отказ, но не
    бесконечное — по истечении PermitTimeout с видом kind, фактическим числом
    ждавших секунд, держателями слотов и числом живых ждущих впереди.
    Умолчание None сохраняет прежнее поведение «ждать бесконечно» для всех
    существующих вызовов.

    #1144: строка ожидания и отказ называют причину, по которой слот не выдан
    именно сейчас (память, нагрузка и давление — со значением и порогом, очередь,
    лимит репозитория, занятые слоты), — из тех же проверок, что выдают слот.
    Ожидание, прерванное сигналом до выдачи слота, оставляет одну строку в stderr
    (слот не выдан, команда не запускалась, сколько ждали, последняя причина)
    и завершается самим сигналом: коды выхода и порядок завершения прежние.

    Повторный вход: если слот этого вида уже держит процесс-предок текущего
    (см. _slot_held_by_ancestor), сразу возвращает (None, index) чужого слота
    — не ждёт и не занимает свой; вызывающий обязан передать это в release(),
    которая для fd=None ничего не освобождает.

    Наряд mem-reaper п.10: load_ok действует только для tests; панель полосы —
    клиент API, CPU почти не грузит, её решают слот и память (mem_ok уже
    включает запас родителя п.2).
    Наряд permit-cpu-psi: PSI cpu илика-worker (cpu_ok) гейтит все виды —
    голод CPU службы тормозит всех; CI-ждущий обходит известную высокую PSI.
    В строгом режиме неизвестная PSI задерживает и CI; причина ожидания
    печатается в строке «жду слот …» и при конечном timeout.
    Наряд mem-reaper п.13: локальный ждущий уступает слот живому CI-ждущему
    (приоритет очереди: CI, потом время).
    Наряд lane-slot-reserve: claim_token (из `reserve`) — свой зарезервированный
    слот берётся в обход очереди (без уступки CI), чужие резервы остаются
    зажатыми; без токена зажатые резервами слоты не предлагаются вовсе.
    Наряд load-plan: plan (запись брони из `plan add`) — место в очереди по
    времени создания брони; ждущий с бронёй уступает слот живым ждущим, стоящим
    впереди (_ahead: срочные, CI-приоритет п.13, более ранняя бронь) — и при
    приоритете CI тоже (возврат P2: порядок брони, а не скорость опроса). Без
    брони приоритет CI действует первые две минуты ожидания обычного локального
    теста. Затем готовый тест и обычный CI сравниваются по времени прихода.
    Возврат attempt 1: токен проверяется и погашается в момент занятия слота
    (_consume_reservation под flock); мёртвый — ReservationDead, слот не
    занимается. Срез _pinned перепроверяется под замком слота (P1-1).
    Возврат attempt 2: живой claim-токен продлевается в ожидании ресурсов
    (refresh_s — троттлинг, 0 — каждый раунд): TTL не истекает, пока панель
    ждёт память, — иначе consume увидел бы мёртвый токен при живом супервайзере.

    Under host memory pressure, use normal test load limits even for CI.
    Urgent work keeps its reserved access within the normal load ceiling.
    Serialize unreserved CI tests against CI holders without inverting
    the existing queue priority or altering plan and claim semantics.
    """
    if queue_class is not None:
        queue_class = QUEUE_ALIASES.get(queue_class, queue_class)
        if queue_class not in QUEUE_CLASSES:
            raise ValueError(f"unknown queue class: {queue_class!r}")
    if spend_usd is not None:
        queue_place(0, spend_usd)
    if urgent and kind not in REPO_LIMITED_KINDS:
        raise ValueError(f"urgent есть только у вида {', '.join(REPO_LIMITED_KINDS)}, не у {kind!r}")
    urgent = urgent and take_slot and claim_token is None
    reentrant_index = _slot_held_by_ancestor(kind)
    if reentrant_index is not None:
        return None, reentrant_index
    options = {"queue_class": queue_class} if queue_class is not None else {}
    if short_test:
        options["short_test"] = True
    waiter = _wait_here(kind, cmd, urgent=urgent, plan=plan, **options)
    my_priority = "ci" if urgent else _my_priority()
    started = time.monotonic()
    deadline = None if timeout_s is None else started + timeout_s
    refreshed = 0.0 if claim_token else None
    # #1144: ожидание, прерванное сигналом ДО выдачи слота (внешний `timeout` шлёт
    # SIGTERM), оставляет одну строку в stderr вместо немой гибели; после строки
    # реакция сигнала восстанавливается — коды выхода и порядок завершения прежние.
    wait_state = {"done": False, "why": None}

    def _say_interrupted(name):
        if not wait_state["done"]:
            why = wait_state["why"]
            _say_best_effort(
                f"error: вид {kind}: ждали {round(time.monotonic() - started)} с "
                f"(пришёл сигнал {name}), слот не выдан, "
                f"команда не запускалась"
                + (f"; последняя причина: {'; '.join(why)}" if why else "")
            )

    def _wait_interrupted(signum, _frame):
        _say_interrupted(signal.Signals(signum).name)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    armed = _arm_wait_signal(_wait_interrupted)
    try:
        announced = None
        reason_counts: dict[str, int] = {}
        wait_rounds = 0
        while True:
            if spend_usd is not None and queue_place((time.monotonic() - started) / 60, spend_usd) == "cloud":
                raise PermitCloud("ожидание превысило 10 минут: облако")
            reaped_late = False
            reserve_note = ""
            skip = _pinned(kind, except_token=claim_token) if take_slot else ()
            fd, index = (
                _free_slots(kind, skip=skip, verify_pins=claim_token or "")
                if take_slot else (None, None)
            )
            try:
                res = resources(kind)
                host_psi = res.get("host_mem_psi")
                pressure_high = (
                    kind == "tests" and host_psi is not None
                    and host_psi >= TESTS_MAX_HOST_MEM_PSI
                )
                ci_relief = my_priority == "ci" and not pressure_high
                # порог строки ожидания — тот же, что решает допуск (#1144)
                load_limit = (CI_MAX_LOAD_PER_CORE if ci_relief
                              else MAX_LOAD_PER_CORE) * res["cores"]
                load_ok = res["load_ok"] or (ci_relief and res["load1"] <= load_limit)
                # PSI гейтит все виды (голод CPU службы тормозит и панели, и pytest);
                # Existing CI priority may bypass measured pressure, not unknown
                # capacity when the reviewed strict mode is enabled.
                cpu_ok = res.get("cpu_ok", True) or my_priority == "ci"
                if REQUIRE_CPU_PSI and res.get("cpu_psi") is None:
                    cpu_ok = False
                io_ok = kind != "tests" or res.get("io_ok", True)
                ready = res["mem_ok"] and cpu_ok and io_ok and (load_ok or kind in ("lane", "review"))
                serialized = False
                serialize_ci = (pressure_high and not urgent and my_priority == "ci"
                                and claim_token is None and plan is None)
                reserve_mb = (_urgent_need_mb() if urgent
                              else _my_reserve_mb() if kind == "tests" else 0)
                deferred = False
                aged = turn_unavailable = False
                if (kind == "tests" and take_slot and my_priority == "local"
                        and not urgent and claim_token is None and plan is None
                        and queue_class is None and time.monotonic() - started >= LOCAL_FAIR_WAIT_SECONDS):
                    aged = _refresh_test_turn(waiter, ready)
                    turn_unavailable = ready and not aged
                if not aged and take_slot and fd is not None and ready and my_priority != "ci" and claim_token is None and not urgent and queue_class is None:
                    # п.4: уступаем только тем CI-ждущим, кого реально можно пустить, и
                    # только когда свободных мест (с моим) не больше их числа
                    if kind in REPO_LIMITED_KINDS:
                        admissible = _ci_admissible(kind, waiter, serialize_ci=pressure_high)
                        deferred = admissible > 0 and 1 + free_slots(kind, except_index=index) <= admissible
                    else:  # lane и review: прежнее правило — любой CI-ждущий впереди
                        deferred = _ci_waiting(kind, waiter)
                # наряд load-plan (возврат P2): порядок брони — при любом приоритете:
                # и CI-процесс с бронью уступает живым ждущим с более ранней бронью
                # (порядок брони, а не прихода в очередь и не скорости опроса)
                if (not deferred and plan is not None and take_slot and fd is not None
                        and ready and claim_token is None and _ahead(kind, waiter) > 0):
                    deferred = True
                if not deferred and take_slot and fd is not None and ready and claim_token is None:
                    if aged:
                        ahead = _ahead(kind, waiter, serialize_ci=pressure_high, skip_index=index)
                    elif queue_class is not None:
                        ahead = _ahead(kind, waiter)
                    else:
                        ahead = _ahead(kind, waiter, explicit_only=True)
                    if ahead and 1 + free_slots(kind, except_index=index) <= ahead:
                        deferred = True
                limited = False
                refused: list[str] = []
                if take_slot:
                    if fd is not None and ready and not deferred:
                        granted_here = False
                        with _repo_admission(kind, index, reserve_mb,
                                            res.get("available_mib", res.get("available_mb")),
                                            urgent=urgent, waiter=waiter if claim_token is None else None,
                                            refused=refused) as allowed:
                            # Recheck under the admission lock, before publishing our holder.
                            # Two contenders can have selected different free slots.
                            if allowed and serialize_ci:
                                serialized = any(h.get("priority") == "ci"
                                                 for h in _live_holders(kind, skip_index=index))
                                allowed = not serialized
                            if allowed:
                                if claim_token is not None and not _consume_reservation(claim_token, kind):
                                    raise ReservationDead(
                                        f"резерв {claim_token} не дожил до занятия слота: "
                                        "истёк, снят или процесс резерва умер"
                                    )
                                # слот выдан: сигнал дальше — прежняя немая реакция
                                wait_state["done"] = True
                                _write_json(
                                    _holder_path(kind, index),
                                    _record(cmd=" ".join(cmd), kind=kind, slot=index,
                                            priority=my_priority,
                                            **({"reserved_mb": reserve_mb, "mem_pgid": os.getpgid(0)}
                                               if reserve_mb else {}),
                                            **({"urgent": True} if urgent else {}),
                                            **({"estimate_s": plan["estimate_s"]}
                                               if plan is not None
                                               and _valid_runtime(plan.get("estimate_s")) else {})),
                                )
                                waiter.unlink(missing_ok=True)
                                granted_here = True
                        if granted_here:  # журнал и выход — вне замка допуска (возврат 1)
                            # запись — фоновым потоком (возврат 2): выдача не ждёт журнал
                            waited = round(time.monotonic() - started)
                            _log_slot_wait_bg(
                                kind, waited, True,
                                _scale_reason_secs(reason_counts, wait_rounds, waited),
                            )
                            return fd, index
                        # сирота в другом слоте: чистим, держателей перечитаем в следующем круге
                        reaped_late = _reap_blocking_orphans(kind, index)
                        if reserve_mb:
                            reserve_note = _reserve_note(kind, index, reserve_mb,
                                                         res.get("available_mib", res.get("available_mb")))
                        limited = REFUSED_REPO_LIMIT in refused
                    if fd is not None:  # ресурсов нет или уступаем CI — отпустим
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                elif ready:
                    # допуск получен: сигнал дальше — прежняя немая реакция
                    wait_state["done"] = True
                    waiter.unlink(missing_ok=True)
                    return None, None
            except BaseException:
                if fd is not None:  # слот не остаётся занятым ни при какой ошибке после выбора
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
                raise
            # #1144: причины круга — из тех же решений, что решают выдачу; помечается
            # строка ожидания, отказ по сроку и строка прерывания сигналом.
            why = _wait_reasons(kind, res, take_slot, fd, load_ok, load_limit,
                                cpu_ok, io_ok, deferred, refused[0] if refused else None, serialized)
            wait_state["why"] = why or None
            round_codes = _wait_reason_codes(
                kind, res, take_slot, fd, skip, load_ok,
                cpu_ok, io_ok, deferred, refused[0] if refused else None, serialized,
                turn_unavailable=turn_unavailable,
            )
            if deadline is not None and time.monotonic() >= deadline:
                if reaped_late:  # нагруженная машина съела срок на очистке: один круг сверх срока
                    reaped_late = False
                    deadline = time.monotonic() + 1.0
                    continue
                holders = _slot_holders(kind)
                ahead = _ahead(kind, waiter, serialize_ci=pressure_high and aged) if take_slot else 0
                waited = round(time.monotonic() - started)
                if waited > 0 and wait_rounds == 0 and round_codes:
                    wait_rounds = 1
                    for code in round_codes:
                        reason_counts[code] = 1
                _log_slot_wait_bg(
                    kind, waited, False,
                    _scale_reason_secs(reason_counts, wait_rounds, waited),
                )  # наблюдение — в потоке, отказ не ждёт
                raise PermitTimeout(
                    f"вид {kind}: ждали {waited} с (лимит {timeout_s} с), "
                    f"слот не выдан, команда не запускалась; держат: "
                    + ("; ".join(holders) if holders else "никто (ждём ресурсы)")
                    + f"; живых ждущих впереди: {ahead}"
                    + ("; не удалось подтвердить старшинство" if turn_unavailable else "")
                    + ("; лимит репозитория: его другой прогон уже держит слот" if limited else "")
                    + (f"; host mem psi {host_psi:g} >= {TESTS_MAX_HOST_MEM_PSI:g}: "
                       "обычный потолок, один прогон tests" if pressure_high else "")
                    + ("; сериализация: другой прогон tests держит слот" if serialized else "")
                    + _memory_wait_note(res)
                    + reserve_note
                    + (f"; последняя причина: {'; '.join(why)}" if why else "")
                )
            if announced is None or time.monotonic() - announced >= ANNOUNCE_SEC:
                ahead = _ahead(kind, waiter, serialize_ci=pressure_high and aged) if take_slot else 0
                stream = sys.stderr if announce is None else announce
                if stream is not None:
                    psi_note = ""
                    if not cpu_ok and res.get("cpu_psi") is not None:
                        psi_note = f", cpu psi {res['cpu_psi']:g} > {_cpu_psi_limit(kind):g}"
                    elif not cpu_ok:
                        psi_note = ", cpu psi unknown"
                    if not io_ok and res.get("io_psi") is not None:
                        psi_note += f", io psi {res['io_psi']:g} > {MAX_IO_PSI:g}"
                    if limited:
                        psi_note += f", лимит репозитория: занято {REPO_LIMIT}"
                    if pressure_high:
                        psi_note += (f", host mem psi {host_psi:g} >= {TESTS_MAX_HOST_MEM_PSI:g}"
                                     ": обычный потолок, один прогон tests")
                    if serialized:
                        psi_note += ", сериализация: другой прогон tests держит слот"
                    if turn_unavailable:
                        psi_note += ", очередь: не удалось подтвердить старшинство"
                    psi_note += reserve_note
                    holders_now = _slot_holders_brief(kind) if take_slot else []
                    print(
                        f"жду слот {kind}, впереди {ahead}, "
                        f"нагрузка {res['load1']}, память {res['available_mb']} МБ"
                        f"{psi_note}{_memory_wait_note(res)}"
                        + (f"; причина: {'; '.join(why)}" if why else "")
                        + (f"; держат: {'; '.join(holders_now)}" if holders_now else ""),
                        file=stream,
                        flush=True,
                    )
                announced = time.monotonic()
            if claim_token and time.monotonic() - refreshed >= refresh_s:
                # Живой супервайзер не даёт резерву истечь в ожидании ресурсов.
                refresh_reservation(claim_token, kind=kind)
                refreshed = time.monotonic()
            (sleep or time.sleep)(1.0)
            if round_codes:
                wait_rounds += 1
                for code in round_codes:
                    reason_counts[code] = reason_counts.get(code, 0) + 1
    finally:
        for signum in armed:
            _disarm_wait_signal(signum, _wait_interrupted)
        waiter.unlink(missing_ok=True)


def release(kind: str, index: int, fd: int | None) -> None:
    if fd is None:  # повторный вход (acquire вернул чужой слот предка) — не наш, не трогаем
        return
    _holder_path(kind, index).unlink(missing_ok=True)
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _ceiling_descendants(root: int) -> list[tuple[int, int]]:
    """Потомки root по ppid из /proc (снимок): [(pid, starttime)]; нечитаемые записи пропускаются."""
    children: dict[int, list[tuple[int, int]]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for name in names:
        if not name.isdigit():
            continue
        try:
            fields = _read_stat_fields(int(name))
            if fields is not None and fields[0] != "Z":
                children.setdefault(int(fields[1]), []).append(
                    (int(name), int(fields[_STARTTIME_IDX])))
        except (OSError, IndexError, ValueError):
            continue
    out, seen, todo = [], {root}, [root]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child[0] not in seen:
                seen.add(child[0])
                out.append(child)
                todo.append(child[0])
    return out


def _ceiling_kill(pid: int, start: int) -> bool:
    """SIGKILL потомку из снимка через pidfd: сигнал уходит, только если процесс за fd тот же
    (starttime снимка). Номер, доставшийся другому процессу, не трогается; без pidfd — никого."""
    try:
        fd = os.pidfd_open(pid)
    except (OSError, AttributeError):
        return False
    try:
        fields = _read_stat_fields(pid)
        if fields is None or fields[0] == "Z" or int(fields[_STARTTIME_IDX]) != start:
            return False
        signal.pidfd_send_signal(fd, signal.SIGKILL)
        return True
    except (OSError, IndexError, ValueError):
        return False
    finally:
        os.close(fd)


def _ceiling_kill_tree(rounds: int = 20) -> None:
    """Повторяет снимок и гашение, пока снимок не пуст (не больше rounds кругов): потомок,
    рождённый fork между кругами, попадает в следующий снимок."""
    for _ in range(rounds):
        found = _ceiling_descendants(os.getpid())
        if not found:
            return
        for pid, start in found:
            _ceiling_kill(pid, start)


def _say_best_effort(text: str, wait_s: float = 1.0) -> None:
    """Строка в stderr без права сорвать или задержать сигналы: закрытый канал (BrokenPipeError)
    глотается, заблокированная запись ждётся не дольше wait_s в отдельном потоке."""
    def write():
        try:
            print(text, file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001 — диагностика не обязательна
            pass
    try:
        writer = threading.Thread(target=write, name="hw-permit-ceiling-say", daemon=True)
        writer.start()
        writer.join(wait_s)
    except RuntimeError:  # поток не создан — без строки
        pass


class _Ceiling:
    """Сторож держателя внутри процесса. По истечении limit_s: SIGKILL потомкам по снимкам /proc
    (воркеры xdist и их подпроцессы, в том числе унаследовавшие fd слота через fork), SIGTERM себе,
    через срок паузы SIGKILL себе. Слот держит flock процесса, ядро снимает его со смертью.

    stop() и выстрел сериализованы замком: после stop() сигналов нет; выстрел, начатый до stop(),
    завершается до освобождения слота вызывающим. Границы: обход идёт по ppid, поэтому потомок,
    чей родитель умер и который переподчинён init (двойной fork), не виден; fork держателя в
    промежутке после последнего снимка и до SIGTERM себе тоже не виден. Без pidfd потомкам
    сигналов нет (номер процесса без pidfd мог достаться чужому)."""

    def __init__(self, kind: str, limit_s: float):
        self.kind, self.limit_s = kind, limit_s
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        try:  # срок паузы читается сейчас: предупреждение о неверном значении не в момент выстрела
            self._grace_s = _kill_grace_s()
        except Exception:  # noqa: BLE001 — запись предупреждения в закрытый stderr
            self._grace_s = KILL_GRACE_DEFAULT_S
        self._thread = threading.Thread(target=self._watch, name="hw-permit-ceiling", daemon=True)

    def start(self) -> "_Ceiling":
        self._thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            self._stopped.set()

    def _fire(self, signum: int, kill_tree: bool) -> bool:
        with self._lock:
            if self._stopped.is_set():
                return False
            if kill_tree:
                _ceiling_kill_tree()
            os.kill(os.getpid(), signum)
            return True

    def _watch(self) -> None:
        if self._stopped.wait(self.limit_s):
            return
        _say_best_effort(f"error: hw-permit: слот {self.kind} занят дольше {self.limit_s:g} с, "
                         "процесс и его потомки завершаются (HW_PERMIT_TESTS_MAX_RUNTIME)")
        if not self._fire(signal.SIGTERM, kill_tree=True):
            return
        if self._stopped.wait(self._grace_s):
            return
        self._fire(signal.SIGKILL, kill_tree=True)


@contextmanager
def permit(kind: str):
    """Контекстный менеджер для вызова из других программ: with permit("tests"): …

    Свой слот tests (не слот предка) держится не дольше TESTS_MAX_RUNTIME_S: дальше процесс
    завершается сам вместе с потомками (_Ceiling), иначе зависший держатель занимает место часами."""
    if kind not in SLOTS:
        raise ValueError(f"неизвестный вид {kind!r}; есть {', '.join(KINDS)}")
    fd, index = acquire(kind, ["<python permit>"])
    ceiling = None
    try:
        if kind == "tests" and fd is not None:
            ceiling = _Ceiling(kind, TESTS_MAX_RUNTIME_S).start()
        yield index
    finally:
        if ceiling is not None:
            ceiling.stop()
        release(kind, index, fd)


# --- Команды -------------------------------------------------------------------


def cmd_run(kind: str, cmd: list[str], take_slot=True,
            timeout_s: float | None = None,
            claim_token: str | None = None,
            urgent: bool = False, max_runtime_s: float | None = None,
            plan_token: str | None = None) -> int:
    """Совместимый int-API: код возврата run_result без причины завершения."""
    return run_result(kind, cmd, take_slot=take_slot, timeout_s=timeout_s,
                      claim_token=claim_token, urgent=urgent, max_runtime_s=max_runtime_s,
                      plan_token=plan_token)[0]


def _valid_runtime(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def run_result(kind: str, cmd: list[str], take_slot=True,
               timeout_s: float | None = None,
               claim_token: str | None = None,
               stats: dict | None = None,
               urgent: bool = False,
               max_runtime_s: float | None = None,
               plan_token: str | None = None) -> tuple[int, bool]:
    """(rc, admission_timeout): причина принадлежит этому вызову, общего состояния нет.

    admission_timeout=True только если истекло ОЖИДАНИЕ слота (команда не запускалась);
    rc 124 самой команды (например, `timeout` внутри теста) его не взводит.

    Запускает команду под слотом; PermitTimeout → понятное сообщение, rc 124.

    rc 124 — как у coreutils timeout: время ожидания слота истекло, команда
    не запускалась (наряд svyaz-board-automerge: не голый traceback).
    Наряд lane-slot-reserve: claim_token берёт свой зарезервированный слот
    в обход очереди и гасится в момент занятия (acquire); мёртвый токен —
    отказ rc 3: и до ожидания, и если умер, пока ждали ресурсы (P1-2).
    Б3: urgent (только tests, без claim) требует max_runtime_s > 0: по истечении срока
    дерево гасится тем же завершением, что и отмена, rc 124, admission_timeout=False
    (команда запускалась). Отказ по аргументам: rc 2, команда не запускается.
    Наряд load-plan: plan_token — старт по брони (plan add): место в очереди по
    времени создания брони; повторный старт по той же брони отклонён (rc 2).
    Строгий режим HW_PERMIT_REQUIRE_PLAN=1 отклоняет локальный старт без брони
    (rc 2); путь CI exempt и бронирует себя сам в момент входа (авто-бронь).

    A caller may preseed stats["clean"] to receive the child cleanup result.
    None means no confirmation. The default timing-only shape is unchanged.
    """
    if stats is not None and "clean" in stats:
        stats["clean"] = None
    if urgent and (kind not in REPO_LIMITED_KINDS or claim_token or not take_slot):
        print(f"error: urgent допустим только для вида tests без --claim и --no-slot (вид {kind})",
              file=sys.stderr)
        return 2, False
    if (urgent or max_runtime_s is not None) and not _valid_runtime(max_runtime_s):
        print("error: urgent требует положительный --max-runtime (секунды); "
              f"получено {max_runtime_s!r}", file=sys.stderr)
        return 2, False
    plan = None
    if plan_token is not None:
        plan = _plan_for_run(plan_token, kind)
        if plan is None:
            return 2, False
        if not _plan_bind_runner(plan["id"]):
            # у ждущей брони живой владелец: его привязку не трогаем, отказ
            bound = _read_plan(plan["id"])
            print(f"error: бронь {plan['id']} уже ждёт живого владельца "
                  f"(pid {bound.get('pid') if bound else '?'}); второй запуск с тем же "
                  "token отклонён; нужна своя: hw-permit plan add", file=sys.stderr)
            return 2, False
    elif _ci_entry() and kind in PLAN_KINDS and take_slot:
        # путь CI без правок workflow: CI бронирует себя сам в момент входа;
        # порядок CI не меняется (приоритет п.13 остаётся, время брони ≈ время прихода)
        plan = plan_add(kind, "ci", repo=os.environ.get("GITHUB_REPOSITORY", ""), auto=True)
        _plan_bind_runner(plan["id"])
    if (plan is None and take_slot and not urgent
            and os.environ.get("HW_PERMIT_REQUIRE_PLAN", "") == "1"
            and not _ci_entry()):
        print("error: режим обязательной брони (HW_PERMIT_REQUIRE_PLAN=1): запуск без "
              "брони отклонён; создайте её: hw-permit plan add, затем run --plan <token>",
              file=sys.stderr)
        return 2, False
    if claim_token and _live_reservation(claim_token, kind) is None:
        print(
            f"error: резерв {claim_token} не живой: истёк, снят или "
            "процесс резерва умер",
            file=sys.stderr,
        )
        return 3, False
    t_wait = time.monotonic()
    try:
        # Only a child with an enforced wall-clock cap qualifies.
        short = (kind == "tests" and take_slot and not urgent and not claim_token
                 and plan is None and max_runtime_s is not None and max_runtime_s <= SHORT_TEST_SECONDS
                 and _my_priority() == "local")
        fd, index = acquire(kind, cmd, take_slot=take_slot, timeout_s=timeout_s,
                            claim_token=claim_token, urgent=urgent, plan=plan,
                            **({"short_test": True} if short else {}))
    except PermitTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        _put_stat(stats, "wait_s", time.monotonic() - t_wait)
        return 124, True
    except ReservationDead as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3, False
    waited_s = time.monotonic() - t_wait
    _put_stat(stats, "wait_s", waited_s)
    if plan is not None and not _mark_plan_used(plan["id"]):
        # возврат P2: конкурентный запуск с тем же token проиграл атомарную
        # пометку (бронь занята или принадлежит другому владельцу) — слот
        # возвращаем, историю брони не трогаем
        release(kind, index, fd)
        print(f"error: бронь {plan['id']} занята другим запуском или принадлежит "
              "другому владельцу; нужна новая: hw-permit plan add", file=sys.stderr)
        return 2, False
    clean = False  # неожиданное исключение — слот не возвращаем под возможными процессами
    try:
        t_run = time.monotonic()
        try:
            if fd is None:
                # Слот держит предок (или слот не берём): новую сессию не создаём, ребёнок
                # остаётся в группе внешнего держателя, и очистка внешнего покрывает его.
                if max_runtime_s is not None:
                    # срок здесь убил бы только прямого ребёнка, потомки остались бы: дерево
                    # гасится лишь у держателя слота, поэтому вложенный запуск со сроком отказывает
                    print("error: вложенный запуск со сроком отказан: слот держит предок, "
                          "дерево гасит он (задайте срок внешнему запуску)", file=sys.stderr)
                    return 2, False
                env = os.environ.copy()
                env["HW_PERMIT_HELD"] = kind
                rc, clean = subprocess.run(cmd, env=env).returncode, True
            else:
                if max_runtime_s is None and kind == "tests":
                    max_runtime_s = TESTS_MAX_RUNTIME_S  # потолок держателя без своего срока
                rc, clean = _run_child_tree(kind, cmd, index, max_runtime_s)
            return rc, False
        finally:
            run_seconds = time.monotonic() - t_run
            _put_stat(stats, "run_s", run_seconds)
            if stats is not None and "clean" in stats:
                stats["clean"] = clean
            if plan is not None:
                _plan_done(plan["id"], run_seconds)
    finally:
        if clean:
            release(kind, index, fd)
        else:
            _leave_pending(kind, index, fd)


def _put_stat(stats, key: str, seconds: float) -> None:
    if stats is not None:
        stats[key] = round(seconds, 1)


def _leave_pending(kind: str, index: int, fd: int | None) -> None:
    """Группа не подтверждена пустой: запись остаётся (cleanup_pending), замок
    отпускается, следующий acquire видит живую группу/неизвестность и дочищает."""
    if fd is None:
        return
    try:
        rec = _read_record(kind, index) or {}
        rec["cleanup_pending"] = True
        _write_json(_holder_path(kind, index), rec)
    except OSError:
        pass
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _write_group_identity(kind: str, index: int, ident: dict) -> None:
    path = _holder_path(kind, index)
    data = json.loads(_read_regular_text(path))
    data.update(ident)
    _write_json(path, data)


def _install_handlers(received: list) -> dict:
    """SIGTERM/SIGINT/SIGHUP только запоминаются; вне главного потока — не ставим."""
    old = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            old[sig] = signal.signal(sig, lambda signum, _f: received.append(signum))
    except ValueError:
        pass
    return old


def _start_child(cmd: list[str], env: dict, leaf: Path | None = None):
    """(proc, start_wfd, ready_rfd): помощник стартует в своей сессии, входит в лист,
    пишет «вошёл» в ready и ждёт на барьере старта."""
    rfd, wfd = os.pipe()
    ready_r, ready_w = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _CHILD_HELPER, str(rfd), str(ready_w),
             str(os.getpid()), str(leaf) if leaf else "-", *cmd],
            env=env, start_new_session=True, pass_fds=(rfd, ready_w))
    except BaseException:
        os.close(wfd)
        os.close(ready_r)
        raise
    finally:
        os.close(rfd)
        os.close(ready_w)
    return proc, wfd, ready_r


def _await_entered(ready_r: int, limit_s: float) -> bool:
    """True — помощник сообщил «вошёл» (EOF или тишина — нет)."""
    try:
        ready, _w, _x = select.select([ready_r], [], [], limit_s)
        return bool(ready) and os.read(ready_r, 1) == b"e"
    except OSError:
        return False
    finally:
        os.close(ready_r)


def _reap_direct_child(proc, limit_s: float) -> bool:
    try:
        proc.wait(timeout=limit_s)
        return True
    except subprocess.TimeoutExpired:
        return False


def _run_child_tree(kind: str, cmd: list[str], index: int | None,
                    max_runtime_s: float | None = None) -> tuple[int, bool]:
    """(rc, clean). Отмена гасит всё дерево ДО возврата слота.

    С делегированной cgroup дерево живёт в листе и пустота доказана `populated 0`;
    иначе гашение по группе процессов без доказательства (`proof: none`).
    clean=False — пустота не подтверждена: вызывающий слот не возвращает.
    rc: 128+сигнал при отмене; max_runtime_s истёк — дерево гасится тем же путём, rc 124."""
    env = os.environ.copy()
    env["HW_PERMIT_HELD"] = kind  # быстрый путь для потомков (см. _slot_held_by_ancestor)
    received: list[int] = []
    old = _install_handlers(received)  # ДО запуска ребёнка
    leaf = _make_leaf(kind, index) if index is not None else None
    if leaf is None:
        print(_NO_CGROUP_NOTE, file=sys.stderr)
    try:
        try:
            proc, wfd, ready = _start_child(cmd, env, leaf)
        except OSError as exc:
            print(f"error: не удалось запустить {cmd[0]!r}: {exc}", file=sys.stderr)
            _drop_leaf(leaf)
            return 70, True
        try:
            if not _await_entered(ready, HELPER_ENTER_WAIT_S):
                raise OSError("помощник не сообщил о входе")
            # start_new_session: pgid == pid ребёнка; в записи держателя — до «старта».
            ident = (_leaf_identity(leaf) if leaf is not None
                     else {**_group_identity(proc.pid), "proof": "none"})
            if index is not None:
                _write_group_identity(kind, index, ident)
            # Проверка received и запись «g» — одно решение: обрабатываемые сигналы на это
            # время заблокированы (держатель — главный поток, где стоят обработчики), иначе
            # отмена между проверкой и записью запустила бы команду уже после «отмены».
            # Отложенный сигнал придёт после снятия маски и пойдёт обычной очисткой.
            prev_mask = (signal.pthread_sigmask(signal.SIG_BLOCK, list(old)) if old else None)
            try:
                if not received:  # отмена принята до барьера: команда не стартует (EOF)
                    os.write(wfd, b"g")
            finally:
                if prev_mask is not None:
                    signal.pthread_sigmask(signal.SIG_SETMASK, prev_mask)
        except (OSError, ValueError) as exc:
            print(f"error: не записана идентичность группы пропуска, команда не запущена: {exc}",
                  file=sys.stderr)
            proc.kill()  # помощник ещё не exec'нул команду: внуков нет
            reaped = _reap_direct_child(proc, CHILD_REAP_WAIT_S)
            return 70, reaped and _drop_leaf(leaf)
        finally:
            os.close(wfd)
        deadline = None if max_runtime_s is None else time.monotonic() + max_runtime_s
        expired = False
        while proc.poll() is None and not received:
            if deadline is not None and time.monotonic() >= deadline:
                expired = True
                # закрытый раннером stderr не должен сорвать гашение дерева
                _say_best_effort(f"error: срок работы {max_runtime_s} с истёк, дерево останавливается")
                break
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        if leaf is not None:
            state = _terminate_leaf(ident, kind, index, tick=proc.poll)  # при отмене и для отставших внуков
        else:
            state = _terminate_group(ident)
        reaped = _reap_direct_child(proc, CHILD_REAP_WAIT_S)
        rc = (128 + received[0]) if received else 124 if expired else proc.returncode
        clean = state.status == "empty" and reaped
        if not clean:
            print(f"error: группа пропуска не подтверждена пустой ({state.status}: "
                  f"{state.why}); слот остаётся занятым", file=sys.stderr)
        return rc, clean
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _shown(value: str, limit: int = 60) -> str:
    """Поле чужой записи для показа: управляющие символы заменены, длина ограничена."""
    text = _CONTROL_RE.sub("?", value)
    return text if len(text) <= limit else text[:limit] + "…"


def _repo_note(data: dict) -> str:
    repo, run = _shown(_repo_of(data)), _shown(_run_of(data), 30)
    note = f" [{repo}{' run ' + run if run else ''}]" if repo else ""
    reserved = _reserved_of(data)
    return note + (f" резерв {reserved} МБ" if reserved else "")


# Safe diagnostics are deliberately separate from legacy pruning readers.
_SAFE_RECORD_BYTES = 16384
_SAFE_ENTRY_LIMIT = 256
_SAFE_SLOT_LIMIT = 128


def _safe_directory(name, parent_fd=None):
    """Open one directory without following its final component's symlink."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                   dir_fd=parent_fd)


def _safe_record(name, directory_fd, slot=None):
    """Bounded regular-file read; never returns user-controlled text."""
    result = {"slot": slot, "pid": None, "process_state": "unknown",
              "record_state": "unreadable"}
    fd = None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _SAFE_RECORD_BYTES:
            result["record_state"] = "invalid"
            return result, None
        raw = os.read(fd, _SAFE_RECORD_BYTES + 1)
        if len(raw) > _SAFE_RECORD_BYTES:
            result["record_state"] = "invalid"
            return result, None
        data = json.loads(raw)
        if not isinstance(data, dict):
            result["record_state"] = "invalid"
            return result, None
        result["record_state"] = "readable"
        pid = data.get("pid")
        if type(pid) is int and pid > 0:
            result["pid"] = pid
            try:
                result["process_state"] = "alive" if _alive(pid) else "dead"
            except (OSError, OverflowError, ValueError):
                pass
        if slot is None and type(data.get("slot")) is int and data["slot"] >= 0:
            result["slot"] = data["slot"]
        return result, data.get("kind") if data.get("kind") in KINDS else None
    except FileNotFoundError:
        result["record_state"] = "absent"
    except (ValueError, UnicodeError, RecursionError):
        result["record_state"] = "invalid"
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return result, None


def _safe_collection(name, root_fd, kind, reservations=False):
    records = []
    incomplete = False
    fd = None
    try:
        fd = _safe_directory(name, root_fd)
        with os.scandir(fd) as entries:
            for count, entry in enumerate(entries):
                if count >= _SAFE_ENTRY_LIMIT:
                    incomplete = True
                    break
                if not entry.name.endswith(".json"):
                    continue
                record, record_kind = _safe_record(entry.name, fd)
                if reservations and record_kind != kind:
                    if record_kind is None:
                        incomplete = True
                    continue
                records.append(record)
                incomplete |= record["record_state"] != "readable"
    except FileNotFoundError:
        pass
    except OSError:
        incomplete = True
    finally:
        if fd is not None:
            os.close(fd)
    return records, incomplete


def cmd_safe_status() -> int:
    """Advisory metadata only, not verified occupancy/identity or admission."""
    raw_resources = resources()
    safe_resources = {}
    for key in ("available_mb", "load1", "cores", "parent_head_mb", "cpu_psi"):
        value = raw_resources.get(key)
        try:
            finite = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            finite = False
        safe_resources[key] = value if finite else None
    for key in ("mem_ok", "load_ok", "cpu_ok"):
        value = raw_resources.get(key)
        safe_resources[key] = value if type(value) is bool else None
    root_fd = None
    root_error = False
    try:
        root_fd = _safe_directory(SLOT_DIR)
    except FileNotFoundError:
        pass
    except OSError:
        root_error = True
    report = {}
    try:
        for kind in KINDS:
            configured = SLOTS[kind]
            held = []
            incomplete = root_error or configured > _SAFE_SLOT_LIMIT
            for slot in range(min(configured, _SAFE_SLOT_LIMIT)):
                if root_fd is None:
                    record = {"slot": slot, "pid": None, "process_state": "unknown",
                              "record_state": "unreadable" if root_error else "absent"}
                else:
                    record, _ = _safe_record(f"{kind}-{slot}.json", root_fd, slot)
                held.append(record)
                incomplete |= record["record_state"] in ("invalid", "unreadable")
            waiting, reservations = [], []
            if root_fd is not None:
                waiting, error = _safe_collection(f"{kind}.waiters", root_fd, kind)
                incomplete |= error
                reservations, error = _safe_collection("reservations", root_fd, kind, True)
                incomplete |= error
            report[kind] = {"slots": configured,
                            "ci_job_slots_annotation": configured if kind in REPO_LIMITED_KINDS else None,
                            "ci_job_slots_scope": ("repo_limited_any_free_slot"
                                                   if kind in REPO_LIMITED_KINDS else None),
                            "held": held, "waiting": waiting, "reservations": reservations,
                            "incomplete": incomplete}
    finally:
        if root_fd is not None:
            os.close(root_fd)
    print(json.dumps({"schema_version": 1, "observation_only": True,
                      "occupancy_verified": False, "ownership_verified": False,
                      "resource_semantics": "legacy_observation_not_effective_capacity",
                      "resources": safe_resources, "kinds": report}, ensure_ascii=False,
                     allow_nan=False))
    return 0


# --- Сверка держателей CI-слотов с GitHub (status --github-check) ----------------
#
# Сигнал о зависшем месте (инцидент 12.12.2026: прогон Shopware 49098204729,
# попытка 1, завершился failure, а процесс-держатель слота tests остался жив
# и держал место). Только наблюдение: ничего не убивается, не освобождается и
# не чистится. Сеть (gh api) ходит исключительно эта секция и только по флагу:
# путь выдачи слотов (acquire/cmd_run) в сеть не ходит никогда. Любой сбой
# сверки — state unknown, status обязан завершаться кодом 0.

_GH_CHECK_TIMEOUT_S = 15.0  # потолок одного запроса gh api
_GH_COMPLETED_AGE_S = 120.0  # завершение свежее — сигнал ещё не ставим (just_completed)
_GH_START_SKEW_S = 5.0  # допуск: старт процесса не позже started записи + 5 с
_GH_RUN_ID_RE = re.compile(r"[0-9]{1,20}")  # идентификатор прогона GitHub
_GH_ATTEMPT_RE = re.compile(r"[0-9]{1,6}")  # попытка прогона GitHub
# Статусы незавершённой попытки (GitHub Actions API); иное, кроме completed, — unknown
_GH_ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})


def _attempt_of(data: dict) -> str:
    """Попытка прогона из записи держателя; пусто — поля нет (старая запись)."""
    value = data.get("attempt")
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _boot_time_epoch() -> int | None:
    """btime из /proc/stat — секунды эпохи загрузки хоста; None — не прочитан."""
    try:
        text = Path("/proc/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("btime "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _clock_hz() -> float:
    """CLK_TCK хоста; общепринятые 100, если sysconf недоступен."""
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError):
        return 100.0


def _proc_state_and_start(pid: int) -> tuple[str, float] | None:
    """(состояние, время старта) процесса из одного чтения /proc/<pid>/stat: состояние —
    поле 3 (Z/X — завершён, os.kill(pid, 0) отвечает «жив» и для зомби), старт —
    starttime / CLK_TCK + btime. Одно чтение: процесс не может стать зомби между
    полями. None — прочитать не удалось (процесс исчез, нет /proc): личность не доказана."""
    try:
        fields = _read_stat_fields(pid)
    except OSError:
        return None
    btime = _boot_time_epoch()
    if not fields or btime is None:
        return None
    try:
        return fields[0], btime + int(fields[_STARTTIME_IDX]) / _clock_hz()
    except (IndexError, ValueError):
        return None


def _started_epoch(rec: dict) -> float | None:
    """Время started записи держателя в секундах эпохи; None — не разбирается."""
    return _started_stamp(rec.get("started"))  # исходная метка, без округления возраста


def _parse_iso_utc(value) -> float | None:
    """updated_at прогона (ISO 8601 с поясом, у GitHub — Z) в секунды эпохи."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:  # без пояса время не сверяем
        return None
    return parsed.timestamp()


def _gh_attempt_info(repo: str, run: str, attempt: str):
    """(status, conclusion, updated_at) попытки прогона по gh api; None — gh недоступен.

    Аргументы уже проверены регулярными выражениями — сырые значения записей в
    командную строку не подставляются. Единственное место модуля, ходящее в сеть."""
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/runs/{run}/attempts/{attempt}"],
            capture_output=True, text=True, timeout=_GH_CHECK_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        return None
    conclusion, updated_at = data.get("conclusion"), data.get("updated_at")
    return (data["status"],
            conclusion if isinstance(conclusion, str) else None,
            updated_at if isinstance(updated_at, str) else None)


def _github_check_holder(rec: dict, cache: dict) -> dict | None:
    """Сверка одного держателя с GitHub; None — не CI-задание (нет repo или run).

    state: mismatch — попытка завершена, а держатель жив (место не освобождается
    само); running — попытка ещё идёт; unknown — остальное, с reason. gh зовётся
    один раз на уникальную тройку repo/run/attempt — cache живёт вызов status."""
    try:
        repo, run, attempt = _repo_of(rec), _run_of(rec), _attempt_of(rec)
        if not repo or not run:
            return None
        if not attempt:
            return {"state": "unknown", "reason": "no_attempt"}
        if not (_REPO_OWNER_NAME_RE.fullmatch(repo) and _GH_RUN_ID_RE.fullmatch(run)
                and _GH_ATTEMPT_RE.fullmatch(attempt) and int(run) > 0 and int(attempt) > 0):
            return {"state": "unknown", "reason": "bad_fields"}
        key = (repo, run, attempt)
        if key not in cache:
            cache[key] = _gh_attempt_info(repo, run, attempt)
        info = cache[key]
        if info is None:
            return {"state": "unknown", "reason": "github_unavailable"}
        status, conclusion, updated_at = info
        if status in _GH_ACTIVE_STATUSES:
            return {"state": "running"}
        if status != "completed":  # пустой или незнакомый статус — сверка не удалась
            return {"state": "unknown", "reason": "unknown_status"}
        pid = rec.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or not _alive(pid):
            return {"state": "unknown", "reason": "holder_dead"}
        snapshot, started = _proc_state_and_start(pid), _started_epoch(rec)
        if snapshot is None:
            return {"state": "unknown", "reason": "identity_unknown"}
        state, start = snapshot
        if state in ("Z", "X", "x"):  # зомби: процесс завершён, место держит только запись
            return {"state": "unknown", "reason": "holder_dead"}
        if started is None or start > started + _GH_START_SKEW_S:
            # старт процесса позже started записи: pid переиспользован, это не тот процесс
            return {"state": "unknown", "reason": "identity_unknown"}
        completed = _parse_iso_utc(updated_at)
        if completed is None:
            return {"state": "unknown", "reason": "bad_updated_at"}
        if time.time() - completed <= _GH_COMPLETED_AGE_S:
            return {"state": "unknown", "reason": "just_completed"}
        return {"state": "mismatch", "conclusion": conclusion, "completed_at": updated_at,
                "attempt": attempt, "run": run, "repo": repo}
    except Exception:  # noqa: BLE001 — сигнал не вправе сорвать status
        return {"state": "unknown", "reason": "check_failed"}


def _github_check_holders(report: dict) -> dict:
    """Сверка занятых слотов всех видов; сводка {"mismatch": N, "unknown": N, "running": N}.

    Работает по уже прочитанному cmd_status списку held: новых чтений, замков и
    удалений записей нет; поле github ставится только в записи CI-заданий."""
    summary = {"mismatch": 0, "unknown": 0, "running": 0}
    cache: dict[tuple[str, str, str], object] = {}
    for data in report.values():
        for holder in data.get("held", []):
            if not holder:
                continue
            holder.pop("github", None)  # только результат этой сверки, не поле из файла записи
            info = _github_check_holder(holder, cache)
            if info is None:
                continue
            holder["github"] = info
            summary[info["state"]] += 1
    return summary


def _github_signal_line(holder: dict) -> str | None:
    """Строка сигнала под строкой слота; None — не печатать (running или не CI)."""
    info = holder.get("github")
    if not isinstance(info, dict):
        return None
    if info.get("state") == "mismatch":
        return (f"ВНИМАНИЕ: GitHub: попытка {info.get('attempt')} прогона {info.get('run')} "
                f"завершена ({info.get('conclusion')}) в {info.get('completed_at')}, "
                f"а держатель pid {holder.get('pid')} жив — место не освобождается "
                f"само, проверь вручную")
    if info.get("state") == "unknown":
        return f"GitHub: не проверено ({info.get('reason')})"
    return None


def cmd_status(json_output: bool = False, github_check: bool = False) -> int:
    res = resources()
    report: dict[str, dict] = {}
    for kind in KINDS:
        held = [_read_holder(kind, index) for index in range(SLOTS[kind])]
        report[kind] = {
            # круг 2 (Codex): cpu_ok именно этого вида — общий порог здесь не винить
            "cpu_ok": _cpu_ok(res["cpu_psi"], kind),
            "slots": SLOTS[kind],
            "ci_job_slots": SLOTS[kind] if kind in REPO_LIMITED_KINDS else None,
            "held": held,
            # urgent — тот же объект из held (одно чтение): очистка и сверка github действуют и на него
            "urgent": next((h for h in held if h and _urgent_of(h)), None)
            if kind in REPO_LIMITED_KINDS else None,
            "waiting": _waiters(kind),
            "reservations": _reservations(kind),
        }
    # Сверка с GitHub — по уже прочитанным записям: поле github попадает в записи
    # держателей, сводка — на верхний уровень JSON (обе — только при флаге).
    if not github_check:  # поле github бывает только у результата этой сверки
        for data in report.values():
            for holder in data.get("held", []):
                if holder:
                    holder.pop("github", None)
    github_summary = _github_check_holders(report) if github_check else None
    if json_output:
        payload = {"resources": res, "kinds": report}
        if github_summary is not None:
            payload["github_check"] = github_summary
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print(
        f"нагрузка {res['load1']} (ядер {res['cores']}, потолок "
        f"{MAX_LOAD_PER_CORE * res['cores']:.0f}), "
        f"память доступна {res['available_mb']} МБ (порог {MIN_AVAILABLE_MB})"
        + (f", host mem psi {res['host_mem_psi']:g}%"
           + (f" (>= {TESTS_MAX_HOST_MEM_PSI:g}%: tests по обычному потолку, один CI без резерва)"
              if res["host_mem_psi"] >= TESTS_MAX_HOST_MEM_PSI else "")
           if res.get("host_mem_psi") is not None else "")
    )
    for kind in KINDS:
        data = report[kind]
        held = []
        for index, holder in enumerate(data["held"]):
            if holder and holder.get("group_status") == "unknown":
                held.append(f"слот {index}: неизвестно: {holder.get('group_why')} "
                            f"(pid {holder['pid']}, {holder.get('cmd')})")
            elif holder:
                held.append(f"слот {index}: {'urgent ' if _urgent_of(holder) else ''}pid {holder['pid']} {holder.get('cwd')} — {holder.get('cmd')}"
                            f"{_repo_note(holder)}")
            else:
                held.append(f"слот {index}: свободен")
            if holder and github_check:  # сигнал сверки — только при флаге (running молчит)
                signal_line = _github_signal_line(holder)
                if signal_line:
                    held.append(signal_line)
        print(f"{kind} ({sum(1 for h in data['held'] if h)}/{SLOTS[kind]} занято):")
        for line in held:
            print(f"  {line}")
        if kind in REPO_LIMITED_KINDS:
            free = sum(1 for h in data["held"] if not h)
            print(f"  для CI/run_tests доступно слотов: {free} из {SLOTS[kind]} "
                  f"(любой свободный; лимит репозитория: {REPO_LIMIT})")
        for r in data["reservations"]:
            print(
                f"  резерв: {r.get('token', '?')} pid {r.get('pid', '?')} "
                f"{r.get('owner', '?')} — ещё {r.get('left_sec', '?')} с"
            )
        if data["waiting"]:
            for w in data["waiting"]:
                print(f"  ждёт: pid {w['pid']} — {w.get('cmd')} ({w['waited_sec']} с){_repo_note(w)}")
        else:
            print("  ждущих нет")
    return 0


# --- Команды планирования --------------------------------------------------------


def _queue_fact_modules():
    """queue_facts/queue_rank рядом с этим файлом; копия раннерам их не возит.

    Импорт ленивый: hw_permit работает в одиночном файле (permit_copy), а факты
    очереди нужны только плановой синхронизации из чекаута репозитория."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import queue_facts
    import queue_rank
    return queue_facts, queue_rank


def _gh_budget_line() -> str | None:
    """Остаток общей доли запросов GitHub (счётчик hw-ci); None — данных нет.

    Пишет счётчик hw-ci (gh-budget.json в каталоге состояния), здесь только
    чтение: битый или отсутствующий файл — не выдумываем остаток. Окно
    часное; чужое (прошлое) окно означает полный остаток — счётчик сбросится
    при первом же запросе.
    """
    env = os.environ.get("HW_GH_BUDGET_STATE")
    path = Path(env) if env else SLOT_DIR / "gh-budget.json"
    try:
        data = json.loads(_read_regular_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    used, limit, window = data.get("used"), data.get("limit"), data.get("window")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (used, limit, window)) \
            or limit <= 0 or used < 0:
        return None
    hour = int(time.time() // 3600)
    left = max(0, limit - used) if window == hour else limit
    reset = time.strftime("%H:%M", time.localtime((hour + 1) * 3600))
    return f"gh бюджет: осталось {left} из {limit} до {reset} (окно час)"


def cmd_plan_display() -> int:
    """Расписание тяжёлой работы: не длиннее PLAN_SCHEDULE_LINES строк."""
    lines = []
    median = _plan_history_median("tests")
    for index in range(SLOTS["tests"]):
        holder = _read_holder("tests", index)
        if holder is None:
            continue
        age = holder.get("age_sec")
        if not isinstance(age, int):
            tail = ", оценка освобождения — по заявленной длительности брони"
        elif median is not None:
            tail = f", ожидаемо свободен через ~{max(0, int(median - age))} с (история)"
        elif _valid_runtime(holder.get("estimate_s")):
            # истории нет — заявленная оценка брони держателя слота
            tail = (f", ожидаемо свободен через "
                    f"~{max(0, int(holder['estimate_s'] - age))} с (оценка брони)")
        else:
            tail = ", оценка освобождения — по заявленной длительности брони"
        lines.append(f"идёт: tests слот {index} pid {holder.get('pid')} "
                     f"({age if isinstance(age, int) else '?'} с){tail}")
    waiting = sorted((p for p in _all_plans()
                      if p.get("state") == "waiting" and not _plan_dead(p)),
                     key=lambda p: (p.get("created") or 0, p.get("id") or ""))
    for plan in waiting:
        bits = [f"ждёт: {plan.get('kind', '?')} {plan.get('owner', '?')}"]
        if plan.get("repo"):
            bits.append(str(plan["repo"]))
        if plan.get("task_id"):
            bits.append(f"задача {plan['task_id']}")
        if isinstance(plan.get("estimate_s"), (int, float)):
            bits.append(f"~{int(plan['estimate_s'])} с")
        if isinstance(plan.get("gh_requests"), int):
            bits.append(f"gh {plan['gh_requests']}")
        lines.append(" ".join(bits))
    budget_line = _gh_budget_line()
    if budget_line is not None:
        lines.append(budget_line)
    if not lines:
        lines = [f"брони нет; tests свободно слотов {free_slots('tests')} из {SLOTS['tests']}"]
    print("расписание тяжёлой работы (порядок брони — время создания):")
    budget = PLAN_SCHEDULE_LINES - 1
    if len(lines) > budget:
        for line in lines[:budget - 1]:
            print(line)
        print(f"… ещё {len(lines) - (budget - 1)}")
    else:
        for line in lines:
            print(line)
    return 0


def cmd_plan_add(args) -> int:
    if args.kind is None or not args.owner or not str(args.owner).strip():
        print("error: plan add требует --kind и --owner", file=sys.stderr)
        return 2
    if args.estimate_s is not None and not _valid_runtime(args.estimate_s):
        print("error: --estimate-s — положительное число секунд", file=sys.stderr)
        return 2
    if args.gh_requests is not None and args.gh_requests < 0:
        print("error: --gh-requests — неотрицательное целое", file=sys.stderr)
        return 2
    try:
        record = plan_add(args.kind, args.owner, repo=args.repo or "",
                          task_id=args.task_id, estimate_s=args.estimate_s,
                          gh_requests=args.gh_requests)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(record["id"])
    return 0


def cmd_plan_sync(args) -> int:
    """Брони из фактов очереди (queue_facts/queue_rank) в порядке ранга.

    ОТКАЗ (rc 2) с точной причиной: файлы не читаются, очередь не приняла
    политику, факты несвежи или не содержат признака тяжёлой работы (поле
    heavy у задач) — тогда бронь остаётся ручной (hw-permit plan add).
    Повторный запуск по тем же фактам не плодит дубли (ключ прогон/задача).
    """

    def refuse(reason: str) -> int:
        print(f"ОТКАЗ: {reason}", file=sys.stderr)
        return 2

    if not args.native_tasks or not args.facts:
        return refuse("нужны --native-tasks и --facts (файлы очереди, которые читают "
                      "queue_facts/queue_rank); без них бронь создаётся вручную: plan add")
    try:
        raw_tasks = Path(args.native_tasks).read_text(encoding="utf-8")
        raw_facts = Path(args.facts).read_text(encoding="utf-8")
    except OSError as exc:
        return refuse(f"файл очереди не читается: {exc}")
    try:
        tasks = json.loads(raw_tasks)
        facts = json.loads(raw_facts)
    except ValueError as exc:
        return refuse(f"файлы очереди не JSON: {exc}")
    if not isinstance(tasks, list) or not isinstance(facts, dict):
        return refuse("список задач — JSON-массив, факты — JSON-объект (схема queue-ranking)")
    run_id = args.run or facts.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return refuse("прогон очереди не определён (--run или run_id в фактах)")
    try:
        queue_facts, queue_rank = _queue_fact_modules()
    except ImportError as exc:
        return refuse(f"модули фактов очереди не найдены рядом с hw_permit: {exc}")
    mine = [t for t in tasks if isinstance(t, dict) and t.get("run_id") == run_id]
    if not mine:
        return refuse(f"в списке задач нет задач прогона {run_id}")
    adopted = False
    for task in mine:
        try:
            adopted = queue_facts.policy(task) is not None or adopted
        except queue_facts.FactsError as exc:
            return refuse(f"политика очереди задачи {_shown(str(task.get('id')), 40)!r}: {exc}")
    if not adopted:
        return refuse(f"прогон {run_id} не принял политику очереди "
                      "(нет действующей queue_policy)")
    try:
        decision = queue_rank.decide(tasks, facts, run_id=run_id, now=time.time())
    except queue_rank.FactsError as exc:
        return refuse(f"ранжирование фактов: {exc}")
    rows = facts.get("tasks")
    rows = rows if isinstance(rows, dict) else {}
    heavy_rows = {}
    for tid, row in rows.items():
        if isinstance(row, dict) and isinstance(row.get("heavy"), dict):
            heavy_rows[str(tid)] = row["heavy"]
    if not heavy_rows:
        return refuse("в фактах очереди нет признака тяжёлой работы (поле heavy у задач); "
                      "бронируйте вручную: hw-permit plan add")
    ranked = [tid for tid in (decision.get("ordered") or []) if tid in heavy_rows]
    if not ranked:
        return refuse("тяжёлые задачи очереди не допущены к старту "
                      "(hold, разрешение, вместимость или зависимости); брони не созданы")
    created, duplicated, alien = [], [], []
    with _plans_lock():
        existing = {p.get("queue_key") for p in _all_plans()
                    if not (p.get("state") == "waiting" and _plan_dead(p))}
        for tid in ranked:
            if f"{run_id}/{tid}" in existing:
                duplicated.append(tid)
                continue
            heavy = heavy_rows[tid]
            kind = heavy.get("kind")
            if kind not in PLAN_KINDS:
                alien.append(tid)
                continue
            estimate = heavy.get("estimate_s")
            estimate = estimate if _valid_runtime(estimate) else None
            gh = heavy.get("gh_requests")
            gh = gh if isinstance(gh, int) and not isinstance(gh, bool) and gh >= 0 else None
            created.append(_plan_write_new(kind, args.owner or "queue-sync",
                                           task_id=tid, estimate_s=estimate,
                                           gh_requests=gh, queue_key=f"{run_id}/{tid}"))
    for record in created:
        print(f"бронь {record['id']}: вид {record['kind']}, задача {record.get('task_id')}")
    if duplicated:
        print(f"уже была бронь (пропущено): {', '.join(duplicated)}")
    if alien:
        print(f"вид ресурса вне планов (пропущено): {', '.join(alien)}")
    if not created and not duplicated:
        return refuse("поле heavy не разобрано (вид ресурса вне tests/cpu/gh); "
                      "бронируйте вручную: hw-permit plan add")
    if not created:
        print("новых броней нет; расписание: hw-permit plan")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="hw-permit", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="ждёт слот и запускает команду под ним")
    run.add_argument("--kind", choices=KINDS, required=True)
    run.add_argument(
        "--no-slot", action="store_true",
        help="ресурсы проверить, слот не брать (совместимость: прежний путь панели проверяющего)",
    )
    run.add_argument(
        "--timeout", type=float, default=None,
        help="сколько секунд ждать слот (умолчание — бесконечно); истёк — rc 124",
    )
    run.add_argument(
        "--claim", metavar="TOKEN", default=None,
        help="token из reserve: взять свой зарезервированный слот в обход очереди",
    )
    run.add_argument(
        "--urgent", action="store_true",
        help="аварийный проход (только tests): обычный слот внутри общего бюджета; "
             "требует --max-runtime",
    )
    run.add_argument(
        "--max-runtime", type=float, default=None, metavar="SEC",
        help="предел работы команды в секундах; истёк — дерево гасится, rc 124",
    )
    run.add_argument(
        "--plan", metavar="TOKEN", default=None,
        help="старт по брони (plan add): место в очереди по времени создания брони",
    )
    run.add_argument("command", nargs="+")
    reserve = sub.add_parser(
        "reserve",
        help="неблокирующе резервирует свободный слот вида; печатает token",
    )
    reserve.add_argument("--kind", choices=KINDS, required=True)
    reserve.add_argument(
        "--ttl", type=float, default=600.0,
        help="секунды жизни резерва (умолчание 600); мёртвый гаснет сам",
    )
    reserve.add_argument(
        "--owner", required=True, help="кто резервировал (обычно имя полосы)",
    )
    release = sub.add_parser("release", help="снять резерв по token (идемпотентно)")
    release.add_argument("token")
    status = sub.add_parser("status", help="кто держит и кто ждёт; код 0 всегда")
    status_format = status.add_mutually_exclusive_group()
    status_format.add_argument(
        "--json", action="store_true", help="тот же отчёт одним JSON-объектом",
    )
    status_format.add_argument(
        "--safe-json", action="store_true",
        help="read-only metadata without commands/tokens; advisory, not verified ownership",
    )
    status.add_argument(
        "--github-check", action="store_true",
        help="сверяет держателей CI-слотов с GitHub по repo/run/attempt; ходит в сеть "
             "через gh; только сигнал",
    )
    sub.add_parser("memory-burst", help="диагностика временного займа RAM для координатора HWwork")
    plan = sub.add_parser("plan", help="планирование тяжёлой работы: бронь заранее")
    plan.add_argument(
        "action", choices=("add", "sync"), nargs="?", default=None,
        help="без действия — расписание; add — записать бронь; sync — брони из фактов очереди",
    )
    plan.add_argument("--kind", choices=PLAN_KINDS, help="вид ресурса (для add)")
    plan.add_argument("--owner", help="кто бронирует (add) или чьё имя ставить (sync)")
    plan.add_argument("--repo", default="", help="репозиторий работы")
    plan.add_argument("--task-id", default=None, help="задача очереди, если бронь для неё")
    plan.add_argument("--estimate-s", type=float, default=None, metavar="SEC",
                      help="оценка длительности, с")
    plan.add_argument("--gh-requests", type=int, default=None, metavar="N",
                      help="сколько запросов GitHub обещает работа")
    plan.add_argument("--native-tasks", metavar="FILE",
                      help="sync: файл задач очереди (формат queue_facts)")
    plan.add_argument("--facts", metavar="FILE",
                      help="sync: файл наблюдений (схема queue-ranking)")
    plan.add_argument("--run", metavar="RUN_ID", help="sync: прогон очереди")
    args = parser.parse_args(argv)
    if args.cmd == "memory-burst":
        eligible, reason = memory_burst_blocker()
        print(f"local lane resource check: {'candidate' if eligible else 'no burst'} ({reason})")
        print("Check slots/queue separately: hw-permit status --safe-json")
        print("Coordinator runbook: docs/HW_MEMORY_BURST.md")
        return 0
    if args.cmd == "plan":
        if args.action == "add":
            return cmd_plan_add(args)
        if args.action == "sync":
            return cmd_plan_sync(args)
        return cmd_plan_display()
    if args.cmd == "run":
        return cmd_run(
            args.kind, args.command,
            take_slot=not args.no_slot, timeout_s=args.timeout,
            claim_token=args.claim, urgent=args.urgent, max_runtime_s=args.max_runtime,
            plan_token=args.plan,
        )
    if args.cmd == "reserve":
        # Наблюдатель резерва — родитель CLI: lane up, вызвавший reserve
        # подпроцессом, остаётся жив до --claim; вышедшей CLI резерв не хоронит.
        token, refusal = reserve_slot(
            args.kind, args.owner, ttl_s=args.ttl, supervisor_pid=os.getppid(),
        )
        if token is None:
            print(refusal, file=sys.stderr)
            return 3
        print(token)
        return 0
    if args.cmd == "release":
        try:
            existed = release_reservation(args.token)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"резерв {args.token} снят" if existed else f"резерва {args.token} нет")
        return 0
    if args.github_check and args.safe_json:
        status.error("--github-check несовместим с --safe-json")
    if args.safe_json:
        return cmd_safe_status()
    if args.github_check:
        return cmd_status(json_output=args.json, github_check=True)
    return cmd_status(json_output=args.json)  # без флага — прежний вызов без новых аргументов


if __name__ == "__main__":
    sys.exit(main())
