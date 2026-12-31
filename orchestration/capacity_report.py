"""Отчёт по ряду снимков нагрузки (аудит П8/П15) — markdown в stdout.

Ряд пишет capacity_sample.py. Здесь только чтение файлов снимков за N дней:
профиль по часу Europe/Paris (медиана и P90 PSI cpu и memory, доступная память,
swap), пики групп с датой, доля времени у memory.high, связь числа идущих
заданий hw-run с PSI. Данных мало — отчёт так и говорит, вместо профиля по
пяти точкам. PSI берётся some avg10: снимок раз в 5 минут, avg60 сглаживает
меньше, чем шаг ряда.

Границы: это описание того, что было, а не предел числа исполнителей —
корреляция по ряду не доказывает причину, и в ряду нет того, что не работало.
Прирост счётчиков первого снимка окна относится к промежутку до окна и в итоги
не входит; доля у memory.high считается по снимкам, где известны и ток, и порог.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections import defaultdict
from collections.abc import Callable
from itertools import pairwise
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # прагматично: python < 3.9
    ZoneInfo = None  # type: ignore[assignment]

UTC = timezone.utc
TZ = ZoneInfo("Europe/Paris") if ZoneInfo else timezone(timedelta(hours=1))
MIN_SAMPLES = 24  # два часа ряда по 5 минут: меньше — «мало данных»
EXPECTED_STEP_MIN = 5
GAP_MIN = 15  # пропуск больше трёх шагов ряда — заметить
HIGH_SHARE = 0.9  # «у memory.high»: ток не ниже 90 % потолка
FILE_RE = re.compile(r"samples-([0-9]{8})\.jsonl")  # fullmatch: $ пропускал бы перевод строки
SAMPLE_FILE_LIMIT = 64 * 2**20  # день ряда — около 1 MiB; больше — не файл ряда
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hw-capacity"


@dataclass
class Window:
    samples: list[dict]
    count: int = 0
    broken: int = 0
    files: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (имя, чем не обычный файл) — не читались


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def ensure_paris(samples: list[dict]) -> list[dict]:
    """Час Paris по времени снимка; поле paris_hour в строке — только если совпадает."""
    out = []
    for sample in samples:
        ts = _parse_ts(sample.get("ts_utc"))
        if ts is None:
            continue
        local = ts.astimezone(TZ)
        # метка со смещением (+01:00) — в UTC, и только тогда Z: strftime напечатал бы местное
        fixed = dict(sample, ts_utc=ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     ts_paris=local.isoformat(timespec="seconds"), paris_hour=local.hour)
        out.append(fixed)
    out.sort(key=lambda item: item["ts_utc"])
    return out


def load_samples(state_dir: Path, days: int, now: datetime | None = None) -> Window:
    """Снимки за последние days дней, считая сегодняшний; битые строки считаются и пропускаются.

    Как у capacity_sample.previous_sample: битый UTF-8 читается с заменой и такая
    строка — битая; хвост без перевода строки — строка, если это целый JSON,
    иначе битая. Читаются только обычные файлы (без перехода по ссылкам, FIFO
    не открывается): остальное с именем ряда пропускается и помечается.
    """
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    first = today - timedelta(days=max(days, 1) - 1)
    raw: list[dict] = []
    broken = files = 0
    skipped: list[tuple[str, str]] = []
    try:
        names = sorted(entry.name for entry in os.scandir(state_dir))
    except OSError:
        return Window([], 0, 0, 0)
    for name in names:
        match = FILE_RE.fullmatch(name)
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        if not first <= day <= today:
            continue
        try:
            info = os.lstat(state_dir / name)  # сама ссылка, не то, на что указывает
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            skipped.append((name, _not_regular(info.st_mode)))
            continue
        files += 1
        try:
            text = _read_regular(state_dir / name)
        except OSError:
            broken += 1
            continue
        lines = (text[:-1] if text.endswith("\n") else text).split("\n")
        for line in lines:
            if "\ufffd" in line:
                broken += 1
                continue
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except (ValueError, RecursionError):  # глубоко вложенный битый хвост не валит отчёт
                broken += 1
                continue
            if isinstance(data, dict) and _parse_ts(data.get("ts_utc")) is not None:
                raw.append(data)
            else:
                broken += 1
    samples = ensure_paris(raw)
    return Window(samples, len(samples), broken, files, skipped)


def _not_regular(mode: int) -> str:
    return "ссылка" if stat.S_ISLNK(mode) else "FIFO" if stat.S_ISFIFO(mode) else "не обычный файл"


def _read_regular(path: Path) -> str:
    """Обычный файл ряда целиком; ссылка (O_NOFOLLOW), FIFO и файл больше лимита — OSError."""
    fd = os.open(path, READ_FLAGS)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"не обычный файл: {path.name}")
        chunks, size = [], 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > SAMPLE_FILE_LIMIT:
                raise OSError(f"файл ряда больше лимита: {path.name}")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")


# --- статистика -----------------------------------------------------------------


def _values(samples: list[dict], getter: Callable[[dict], object]) -> list[float]:
    out = []
    for sample in samples:
        value = getter(sample)
        if type(value) in (int, float):
            out.append(float(value))
    return out


def _percentile(sorted_values: list[float], share: float) -> float | None:
    """Медиана/P90 линейной интерполяцией (как numpy); пусто — None."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * share
    low = int(position)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def _median(values: list[float]) -> float | None:
    return _percentile(sorted(values), 0.5)


def _p90(values: list[float]) -> float | None:
    return _percentile(sorted(values), 0.9)


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    pairs = list(zip(xs, ys))
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    syy = sum((y - my) ** 2 for _, y in pairs)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / (sxx * syy) ** 0.5


def _fmt(value: float | None, digits: int = 2, unit: str = "") -> str:
    return "—" if value is None else f"{value:.{digits}f}{unit}"


def _mib(kib: float | None) -> float | None:
    return None if kib is None else kib / 1024


def _mib_raw(raw: float | None) -> float | None:
    """Байты cgroup → MiB (имя историческое: до 1048576 MiB читается короче, чем GiB с тремя знаками)."""
    return None if raw is None else raw / 2 ** 20


def _cpu(sample: dict) -> float | None:
    try:
        return float(sample["psi"]["cpu"]["some"]["avg10"])
    except (KeyError, TypeError, ValueError):
        return None


def _mem_psi(sample: dict) -> float | None:
    try:
        return float(sample["psi"]["memory"]["some"]["avg10"])
    except (KeyError, TypeError, ValueError):
        return None


def _avail(sample: dict) -> float | None:
    return _mib(_as_float((sample.get("mem") or {}).get("available_kib")))


def _swap_used(sample: dict) -> float | None:
    mem = sample.get("mem") or {}
    total, free = _as_float(mem.get("swap_total_kib")), _as_float(mem.get("swap_free_kib"))
    return None if total is None or free is None else _mib(total - free)


def _as_float(value: object) -> float | None:
    return float(value) if type(value) in (int, float) else None


def _jobs(sample: dict) -> int | None:
    value = (sample.get("hw_run") or {}).get("jobs_running")
    return value if type(value) is int else None


def _mcp_line(samples: list[dict]) -> list[str]:
    """Одна строка о MCP-помощниках за окно (медиана / максимум числа и памяти);
    поля mcp нет ни в одном снимке — строки нет (старый ряд)."""
    rows = [sample["mcp"] for sample in samples if isinstance(sample.get("mcp"), dict)]
    if not rows:
        return []

    def series(key: str) -> list[float]:
        return [float(row[key]) for row in rows if type(row.get(key)) is int]

    def pair(values: list[float], mib: bool = False, digits: int = 2) -> str:
        if not values:
            return "— / —"
        lo, hi = _median(values), max(values)
        if mib:
            lo, hi = _mib(lo), _mib(hi)
        return f"{_fmt(lo, digits)} / {_fmt(hi, digits)}"

    counts, rss, swap = series("count"), series("rss_anon_kib"), series("swap_kib")
    return [f"MCP-помощники: число {pair(counts, digits=1)} (медиана / максимум), "
            f"RssAnon {pair(rss, mib=True)} MiB, swap {pair(swap, mib=True)} MiB — {len(rows)} снимков с полем."]


# --- разделы отчёта -------------------------------------------------------------

METRICS: tuple[tuple[str, Callable[[dict], object]], ...] = (
    ("PSI cpu some avg10, %", _cpu), ("PSI memory some avg10, %", _mem_psi),
    ("MemAvailable, MiB", _avail), ("swap занят, MiB", _swap_used),
)


def _hourly_table(samples: list[dict]) -> list[str]:
    by_hour: dict[int, list[dict]] = defaultdict(list)
    for sample in samples:
        by_hour[sample["paris_hour"]].append(sample)
    lines = ["| час Paris | снимков | " + " | ".join(f"{name}: медиана / P90" for name, _ in METRICS) + " |",
             "|---|---|" + "---|" * len(METRICS)]
    for hour in range(24):
        bucket = by_hour.get(hour)
        if not bucket:
            continue
        cells = []
        for _, getter in METRICS:
            values = _values(bucket, getter)
            cells.append(f"{_fmt(_median(values))} / {_fmt(_p90(values))}")
        note = "" if len(bucket) >= 3 else " (мало)"
        lines.append(f"| {hour:02d}{note} | {len(bucket)} | " + " | ".join(cells) + " |")
    return lines


def _groups_section(samples: list[dict]) -> list[str]:
    names: list[str] = []
    for sample in samples:
        for name in (sample.get("groups") or {}):
            if name not in names:
                names.append(name)
    lines = ["## Группы cgroup", "",
             "| группа | снимков | пик memory.current, MiB | когда (Paris) | memory.high, MiB | memory.max, MiB"
             " | у high (ток ≥ 90 %) | события high за окно | снимков с ростом high | CPU, с за окно |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for name in names:
        present = [s for s in samples if isinstance((s.get("groups") or {}).get(name), dict)]
        if not present:
            lines.append(f"| {name} | 0 | — | — | — | — | — | — | — | — |")
            continue
        groups = [s["groups"][name] for s in present]

        def field_getter(key: str, group: str = name) -> Callable[[dict], object]:
            return lambda s: s["groups"][group].get(key)

        currents = _values(present, field_getter("memory_current"))
        peak = max(currents) if currents else None
        when = next((s["ts_paris"][:16].replace("T", " ") for s in present
                     if _as_float(s["groups"][name].get("memory_current")) == peak), "—")
        highs = _values(present, field_getter("memory_high"))
        maxes = _values(present, field_getter("memory_max"))

        # «у high» — только снимки, где известны и ток, и порог (порог «max» = неизвестен)
        pairs = [(_as_float(g.get("memory_current")), _as_float(g.get("memory_high"))) for g in groups]
        pairs = [(current, high) for current, high in pairs if current is not None and high is not None]
        near = sum(1 for current, high in pairs if current >= HIGH_SHARE * high)
        share = f"{100 * near / len(pairs):.0f} %" if pairs else "—"
        # прирост первого снимка окна посчитан против снимка до окна — в итоги окна не входит
        inner = groups[1:]

        def totals(key: str) -> list[int]:
            return [d for d in (g.get(key) for g in inner) if type(d) is int]

        known, cpu_known = totals("d_memory_events_high"), totals("d_cpu_usage_usec")
        sum_cells = ([f"{sum(known)} ({len(known)}/{len(inner)} снимков с разницей)", f"{sum(1 for d in known if d > 0)}",
                      f"{sum(cpu_known) / 1e6:.0f} ({len(cpu_known)}/{len(inner)})"] if inner else ["—", "—", "—"])
        lines.append(
            f"| {name} | {len(present)} | {_fmt(_mib_raw(peak))} | {when} | {_fmt(_mib_raw(_median(highs)))}"
            f" | {_fmt(_mib_raw(_median(maxes)))} | {share} | " + " | ".join(sum_cells) + " |")
    return lines


def _jobs_section(samples: list[dict]) -> list[str]:
    by_jobs: dict[int, list[dict]] = defaultdict(list)
    for sample in samples:
        jobs = _jobs(sample)
        if jobs is not None:
            by_jobs[jobs].append(sample)
    lines = ["## Задания hw-run и PSI", "",
             "| идущих заданий | снимков | PSI cpu: медиана / P90 | PSI memory: медиана / P90 | MemAvailable, медиана |",
             "|---|---|---|---|---|"]
    for jobs in sorted(by_jobs):
        bucket = by_jobs[jobs]
        cpu, mem = _values(bucket, _cpu), _values(bucket, _mem_psi)
        note = "" if len(bucket) >= 3 else " (мало)"
        lines.append(f"| {jobs} | {len(bucket)}{note} | {_fmt(_median(cpu))} / {_fmt(_p90(cpu))}"
                     f" | {_fmt(_median(mem))} / {_fmt(_p90(mem))} | {_fmt(_median(_values(bucket, _avail)), 1)} |")
    pairs = [(_jobs(s), _cpu(s)) for s in samples]
    pairs = [(float(x), y) for x, y in pairs if x is not None and y is not None]
    r = _pearson([x for x, _ in pairs], [y for _, y in pairs])
    if r is not None:
        lines += ["", f"Корреляция (Пирсон) числа заданий с PSI cpu: {r:.2f} — связь в ряде, не причина."]
    return lines


def _offset(delta: timedelta | None) -> str:
    minutes = int((delta or timedelta(0)).total_seconds() // 60)
    return f"{'+' if minutes >= 0 else '-'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def _transitions(samples: list[dict]) -> list[str]:
    """Переходы времени Europe/Paris внутри окна: час повторился или пропущен."""
    out = []
    for before, after in pairwise(samples):
        offset_before = datetime.fromisoformat(before["ts_paris"]).utcoffset()
        offset_after = datetime.fromisoformat(after["ts_paris"]).utcoffset()
        if offset_before != offset_after:
            out.append(f"  - {before['ts_paris'][:16].replace('T', ' ')} (UTC{_offset(offset_before)}) → "
                       f"{after['ts_paris'][:16].replace('T', ' ')} (UTC{_offset(offset_after)})")
    return out


def build_report(window: Window, days: int | None = None) -> str:
    samples = ensure_paris(window.samples)
    head = ["# Нагрузка хоста: ряд снимков hw-capacity", ""]
    if samples:
        head.append(f"Окно: {samples[0]['ts_paris'][:16].replace('T', ' ')} … "
                    f"{samples[-1]['ts_paris'][:16].replace('T', ' ')} Paris, файлы: {window.files}.")
    head.append(f"Снимков: {window.count}" + (f", битых строк: {window.broken}" if window.broken else "") + ".")
    if window.skipped:  # как в capacity_sample.rotate: не обычный файл с именем ряда не читается
        head.append("Пропущено файлов ряда не обычных: "
                    + ", ".join(f"{name} ({why})" for name, why in window.skipped) + ".")
    if window.count < MIN_SAMPLES:
        return "\n".join(head + ["", f"**мало данных: {window.count} снимков** — нужно не меньше {MIN_SAMPLES} "
                                  "(два часа ряда по 5 минут); профиль не строится."]) + "\n"
    stamps = [datetime.fromisoformat(s["ts_utc"].replace("Z", "+00:00")) for s in samples]
    gaps = [b - a for a, b in pairwise(stamps) if (b - a) > timedelta(minutes=GAP_MIN)]
    transitions = _transitions(samples)
    head.append(f"Пропуски длиннее {GAP_MIN} мин: {len(gaps)}"
                + (f" (самый большой {max(gaps) / timedelta(minutes=1):.0f} мин)" if gaps else "") + ".")
    if transitions:
        head += ["Переходы времени Europe/Paris в окне:"] + transitions
    psi_known = sum(1 for s in samples if _cpu(s) is not None)
    head.append(f"PSI хоста известен в {psi_known} из {window.count} снимках.")
    head += _mcp_line(samples)
    body = ["", "## Профиль по часу Europe/Paris", ""] + _hourly_table(samples)
    body += ["", "## Группы cgroup", ""] + _groups_section(samples)[2:]
    body += ["", "## Задания hw-run и PSI", ""] + _jobs_section(samples)[2:]
    return "\n".join(head + body) + "\n"


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description="Отчёт по ряду снимков нагрузки хоста (markdown).")
    parser.add_argument("--state-dir", default=str(_state_dir()))
    parser.add_argument("--days", type=int, default=7, help="окно в днях, считая сегодняшний")
    args = parser.parse_args(argv)
    window = load_samples(Path(args.state_dir), args.days, now or datetime.now(UTC))
    print(build_report(window, args.days), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
