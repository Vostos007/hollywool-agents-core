"""Отчёт по ряду снимков (аудит П8/П15): профиль по часу Paris, пики групп, доля у memory.high,
корреляция с числом заданий hw-run, «мало данных», переход времени."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import capacity_report as cr

UTC = timezone.utc
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _at(dt: datetime, cpu: float = 1.0, mem: float = 0.5, avail: int = 40000, swap_used: int = 100,
        jobs: int = 0, worker: int = 1000, scopes: int | None = None) -> dict:
    paris = dt.astimezone(cr.TZ)
    return {
        "schema": 1, "ts_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "ts_paris": paris.isoformat(),
        "paris_hour": paris.hour,
        "psi": {"cpu": {"some": {"avg10": cpu, "avg60": cpu}, "full": {"avg10": 0.0, "avg60": 0.0}},
                "memory": {"some": {"avg10": mem, "avg60": mem}, "full": {"avg10": 0.0, "avg60": 0.0}},
                "io": None},
        "mem": {"available_kib": avail, "swap_total_kib": 1000, "swap_free_kib": 1000 - swap_used},
        "loadavg": [1.0, 1.0, 1.0], "nproc": 16,
        # память группы — байты, как в cgroup; worker задаётся в KiB
        "groups": {"example-worker.service": {"present": True, "memory_current": worker * 1024,
                                            "memory_high": 4000 * 1024, "memory_max": 8000 * 1024,
                                            "memory_events_high": 0,
                                            "memory_events_max": 0, "cpu_usage_usec": 0,
                                            "d_memory_events_high": None, "d_memory_events_max": None,
                                            "d_cpu_usage_usec": None},
                   "ci-night-shift.service": None},
        "hw_run": {"jobs_running": jobs, "jobs_unreadable": 0, "scopes": jobs if scopes is None else scopes},
        "hw_permit": None, "cpu_sec": 0.01,
    }


def _write(tmp_path: Path, samples: list[dict]) -> Path:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    for sample in samples:
        day = datetime.strptime(sample["ts_utc"][:10], "%Y-%m-%d").replace(tzinfo=UTC)
        with open(state / f"samples-{day:%Y%m%d}.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(sample) + "\n")
    return state


def test_too_little_data_is_honest(tmp_path):
    state = _write(tmp_path, [_at(T0 + timedelta(minutes=5 * i)) for i in range(5)])
    report = cr.build_report(cr.load_samples(state, days=7, now=T0 + timedelta(days=1)))
    assert "мало данных: 5 снимков" in report and "42 %" not in report
    assert "медиана" not in report
    assert cr.load_samples(tmp_path / "nothing", days=7, now=T0).samples == []


def test_full_report_numbers(tmp_path):
    samples = []
    for i in range(48):  # 4 часа по 12 снимков (5 минут): 13–16 Paris (T0 = 12:00 UTC)
        samples.append(_at(T0 + timedelta(minutes=5 * i), cpu=i % 12, mem=0.5, avail=40000 + i,
                           jobs=1 if i % 12 < 6 else 3, worker=3900 if i % 12 == 11 else 1000))
    state = _write(tmp_path, samples)
    now = T0 + timedelta(days=1)
    loaded = cr.load_samples(state, days=7, now=now)
    assert loaded.count == 48 and loaded.broken == 0 and loaded.files == 1
    report = cr.build_report(loaded)
    assert "Снимков: 48" in report
    hour = next(line for line in report.splitlines() if line.startswith("| 13 "))
    assert "13" in hour and "5.50" in hour and "9.90" in hour  # медиана и P90 PSI cpu по часу
    assert "39.07" in hour and "0.10" in hour  # MemAvailable и swap (медиана, MiB)
    assert "example-worker.service" in report
    assert "3.81" in report and "2026-11-20 13:55" in report  # пик группы (3900 KiB) с датой Paris: первый из i=11,23,35
    # у memory.high: 4 из 48 снимков с током >= 90 % потолка
    assert "8 %" in report
    corr = report.split("## Задания hw-run и PSI")[1]
    assert "| 1 | 24 |" in corr and "| 3 | 24 |" in corr
    assert "2.5" in corr and "8.5" in corr  # медиана PSI cpu: 0..5 при 1 задании, 6..11 при 3
    assert "2026-11-20 13:00" in report and "2026-11-20 16:55" in report  # окно Paris


def test_hour_is_paris_including_dst_change(tmp_path):
    """25.10.2026 Europe/Paris: 02:00 CEST → 02:00 CET. Час 02 Paris встречается дважды."""
    start = datetime(2026, 10, 24, 21, 0, tzinfo=UTC)  # 23:00 Paris (CEST)
    samples = [_at(start + timedelta(hours=i), cpu=i) for i in range(27)]  # до 23:00 CET 25.10
    state = _write(tmp_path, samples)
    report = cr.build_report(cr.load_samples(state, days=7, now=start + timedelta(days=2)))
    by_hour = {line.split("|")[1].strip().replace(" (мало)", ""): line for line in report.splitlines()
               if line.startswith("| ") and line.split("|")[1].strip()[:2].isdigit()}
    assert "| 02 (мало) | 2 |" in by_hour["02"]  # 02:00 CEST и 02:00 CET в одном часе
    assert "| 03 (мало) | 1 |" in by_hour["03"]
    assert "2026-10-25 02:00 (UTC+02:00) → 2026-10-25 02:00 (UTC+01:00)" in report  # переход отмечен
    assert "| 23 (мало) | 2 |" in by_hour["23"]  # 23:00 в субботу и в воскресенье


def test_load_window_and_broken_lines(tmp_path):
    good = [_at(T0 + timedelta(days=i)) for i in range(3)]  # 20, 21, 22 ноября
    state = _write(tmp_path, good)
    with open(state / "samples-20261121.jsonl", "a", encoding="utf-8") as handle:
        handle.write("{broken\n[]\n")
    loaded = cr.load_samples(state, days=2, now=T0 + timedelta(days=2))  # окно: 21, 22 (сегодня 22)
    assert loaded.count == 2 and loaded.broken == 2 and loaded.files == 2
    assert [s["ts_utc"][:10] for s in loaded.samples] == ["2026-11-21", "2026-11-22"]
    assert all("paris_hour" in s for s in cr.ensure_paris(loaded.samples))


def test_report_without_paris_field_uses_ts_utc(tmp_path):
    sample = _at(T0)
    del sample["paris_hour"], sample["ts_paris"]
    report = cr.build_report(cr.Window([sample], 1, 0))
    assert "мало данных: 1 снимков" in report
    fixed = cr.ensure_paris([sample])[0]
    assert fixed["paris_hour"] == 13 and fixed["ts_paris"].endswith("+01:00")


def test_main_prints_markdown(tmp_path, capsys):
    state = _write(tmp_path, [_at(T0 + timedelta(minutes=5 * i)) for i in range(30)])
    assert cr.main(["--state-dir", str(state), "--days", "3"], now=T0 + timedelta(hours=6)) == 0
    out = capsys.readouterr().out
    assert out.startswith("#") and "Снимков: 30" in out


# --- раунд 2 ревью Codex (ff92ed56) ------------------------------------------------

WORKER = "example-worker.service"


def _worker_row(report: str) -> list[str]:
    row = next(line for line in report.splitlines() if line.startswith(f"| {WORKER} "))
    return [cell.strip() for cell in row.split("|")[1:-1]]


def test_window_totals_exclude_first_sample_deltas(tmp_path):
    """П6: прирост первого снимка окна относится к промежутку до окна — в итоги не входит."""
    samples = [_at(T0 + timedelta(minutes=5 * i)) for i in range(24)]
    samples[0]["groups"][WORKER].update(d_memory_events_high=100, d_memory_events_max=100, d_cpu_usage_usec=10**9)
    for sample in samples[1:]:
        sample["groups"][WORKER].update(d_memory_events_high=1, d_memory_events_max=0, d_cpu_usage_usec=10**6)
    report = cr.build_report(cr.Window(samples, len(samples), 0), 7)
    cells = _worker_row(report)
    assert cells[7] == "23 (23/23 снимков с разницей)" and cells[8] == "23"
    assert cells[9] == "23 (23/23)"
    # один снимок в окне — итогов по приросту нет вовсе (сам раздел групп, окно мало для отчёта)
    assert _worker_row("\n".join(cr._groups_section(samples[:1])))[7:] == ["—", "—", "—"]


def test_high_share_divides_only_by_samples_with_known_current_and_high(tmp_path):
    """П6: доля у memory.high — среди снимков, где известны и ток, и порог."""
    samples = [_at(T0 + timedelta(minutes=5 * i)) for i in range(24)]
    for i, sample in enumerate(samples):
        group = sample["groups"][WORKER]
        if i < 12:
            group.update(memory_high=None, memory_current=10**12)  # без предела: к high не относится
        else:
            group["memory_current"] = (3900 if i % 2 else 1000) * 1024
    cells = _worker_row(cr.build_report(cr.Window(samples, len(samples), 0), 7))
    assert cells[6] == "50 %"  # 6 из 12, а не 6 из 24
    for sample in samples:
        sample["groups"][WORKER]["memory_high"] = None
    assert _worker_row(cr.build_report(cr.Window(samples, len(samples), 0), 7))[6] == "—"


def test_explicit_offset_is_converted_to_utc_before_z():
    """П9: метка со смещением переводится в UTC, а не получает Z к местному времени."""
    fixed = cr.ensure_paris([{**_at(T0), "ts_utc": "2026-11-20T13:00:00+01:00"}])[0]
    assert fixed["ts_utc"] == "2026-11-20T12:00:00Z"
    assert (fixed["paris_hour"], fixed["ts_paris"]) == (13, "2026-11-20T13:00:00+01:00")


def test_autumn_dst_same_wall_time_keeps_two_distinct_instants():
    """П9: 25.10.2026 02:30 CEST и 02:30 CET — разные моменты; порядок по UTC."""
    first = {**_at(T0), "ts_utc": "2026-10-25T02:30:00+02:00"}  # первое 02:30
    second = {**_at(T0), "ts_utc": "2026-10-25T02:30:00+01:00"}  # второе 02:30, час спустя
    a, b = cr.ensure_paris([second, first])
    assert (a["ts_utc"], b["ts_utc"]) == ("2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z")
    assert (a["ts_paris"], b["ts_paris"]) == ("2026-10-25T02:30:00+02:00", "2026-10-25T02:30:00+01:00")
    stamps = [cr._parse_ts(s["ts_utc"]) for s in (a, b)]
    assert stamps[1] - stamps[0] == timedelta(hours=1)


# --- раунд 3 ревью Codex (4e4d4ef0) ------------------------------------------------

REPORT_RUN = ("import sys\nsys.path.insert(0, %r)\nimport capacity_report as cr\n"
              "from datetime import datetime, timezone\n"
              "sys.exit(cr.main(['--state-dir', sys.argv[1], '--days', '7'], now=datetime(2026, 11, 22, tzinfo=timezone.utc)))\n")


def test_only_regular_files_are_read_fifo_and_symlink_are_noted(tmp_path):
    """Раунд 3, П6: FIFO и ссылки с именем ряда не читаются (отчёт не виснет) и помечаются в отчёте."""
    state = _write(tmp_path, [_at(T0 + timedelta(minutes=5 * i)) for i in range(30)])
    os.symlink(state / "samples-20261120.jsonl", state / "samples-20261119.jsonl")
    os.mkfifo(state / "samples-20261118.jsonl")
    script = tmp_path / "run_report.py"
    script.write_text(REPORT_RUN % str(Path(cr.__file__).parent), encoding="utf-8")
    done = subprocess.run([sys.executable, str(script), str(state)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert "Снимков: 30" in done.stdout  # ссылка не удвоила ряд, FIFO не прочитан
    assert ("Пропущено файлов ряда не обычных: samples-20261118.jsonl (FIFO), samples-20261119.jsonl (ссылка)."
            in done.stdout)
    loaded = cr.load_samples(state, days=7, now=datetime(2026, 11, 22, tzinfo=UTC))
    assert (loaded.count, loaded.broken, loaded.files) == (30, 0, 1)
    assert loaded.skipped == [("samples-20261118.jsonl", "FIFO"), ("samples-20261119.jsonl", "ссылка")]
    assert "Пропущено" not in cr.build_report(cr.Window([], 0, 0))


def test_deeply_nested_broken_tail_does_not_crash_report(tmp_path):
    """Ревью r3: глубоко вложенный битый хвост — строка broken, отчёт строится."""
    state = tmp_path / "state"
    state.mkdir()
    now = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
    good = json.dumps({"schema": 3, "ts_utc": "2026-11-27T08:00:00Z", "groups": {}})
    (state / "samples-20261127.jsonl").write_text(good + "\n" + "[" * 100000 + "\n", encoding="utf-8")
    window = cr.load_samples(state, days=7, now=now)
    assert window.broken >= 1 and len(window.samples) == 1


# --- поле mcp (issue #1367) ---------------------------------------------------------


def test_mcp_line_absent_for_old_series_without_field(tmp_path):
    """Старый ряд без поля mcp — строки о MCP-помощниках нет."""
    state = _write(tmp_path, [_at(T0 + timedelta(minutes=5 * i)) for i in range(30)])
    report = cr.build_report(cr.load_samples(state, days=7, now=T0 + timedelta(days=1)))
    assert "MCP-помощники" not in report


def test_mcp_line_median_and_max(tmp_path):
    samples = [_at(T0 + timedelta(minutes=5 * i)) for i in range(30)]
    for i, sample in enumerate(samples):
        sample["mcp"] = {"count": 2 + i % 2, "rss_anon_kib": 512 * (i + 1), "swap_kib": 0,
                         "by_owner": {"claude": 2}}
    state = _write(tmp_path, samples)
    report = cr.build_report(cr.load_samples(state, days=7, now=T0 + timedelta(days=1)))
    line = next(line for line in report.splitlines() if line.startswith("MCP-помощники"))
    assert "2.5 / 3.0" in line  # медиана / максимум числа помощников
    assert "7.75 / 15.00" in line  # RssAnon, MiB: медиана 512*15.5/1024, максимум 512*30/1024
    assert "0.00 / 0.00" in line and "30 снимков с полем" in line
