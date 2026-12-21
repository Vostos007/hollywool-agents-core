#!/usr/bin/env python3
"""Замер быстродействия плагина hw-run на синтетическом каталоге заданий.

Не тест, а ручной скрипт: строит каталог заданий с N записями (структура как в
тестах плагина: status.json/request.json/result.json + wrap-метаданные), кладёт
фейковый hw-run на PATH (тот же контракт, что в tests/test_hw_run_plugin.py,
без реальных запусков) и меряет подкоманды list/status/result:

* время — медиана 5 прогонов отдельного процесса (как зовёт Claude Code);
* память — пик аллокаций питона внутри процесса (tracemalloc), отдельный
  прогон с перехватом stdout.

Запуск:
  python3 tests/bench_hw_run_plugin.py [N ...] [--profile] [--view-script PATH]

--profile печатает топ функций cProfile для N (последнего) по list/status/result.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEW_SCRIPT = REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts" / "hw_run_view.py"
RUNS = 5
ANSWER_SIZE = 4000  # знаков в answer готового задания: ближе к реальному итогу

# Фейковый hw-run: тот же контракт, что в тестах плагина, только list/status/result.
# Секретов нет: подставные значения вымышленные.
FAKE_HW_RUN = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

jobs = Path(os.environ["HW_RUN_JOBS"])
args = sys.argv[1:]
cmd = args[0] if args else ""
job = args[1] if len(args) > 1 else ""
status_path = jobs / job / "status.json"
if cmd == "list":
    out = []
    for d in sorted(jobs.iterdir()):
        if (d / "status.json").exists():
            out.append({"job_id": d.name, **json.loads((d / "status.json").read_text())})
    print(json.dumps({"jobs": out}))
elif not status_path.exists():
    print(json.dumps({"status": "refused", "reason": "unknown job", "elapsed_s": 0.0}))
    sys.exit(2)
elif cmd == "status":
    print(json.dumps({"job_id": job, **json.loads(status_path.read_text())}))
elif cmd == "result":
    result_path = jobs / job / "result.json"
    if result_path.exists():
        print(result_path.read_text())
    else:
        status = json.loads(status_path.read_text())
        print(json.dumps({"job_id": job, "status": status.get("state"),
                          "reason": status.get("reason")}))
"""


def make_jobs(root: Path, n: int) -> tuple[Path, str, str]:
    """Каталог заданий с N записями: каждый 7-й идёт (running), остальные готовые
    done без outcome.json — для списка это худший случай (классификация).
    Возвращает (jobs, running_sample, done_sample): выборки для status/result."""
    jobs = root / "jobs"
    jobs.mkdir(parents=True)
    wrap = root / "state" / "hw-run" / "wrap"
    wrap.mkdir(parents=True)
    answer = ("итог задания: тесты зелёные, правки в файлах сделаны. " * 100)[:ANSWER_SIZE]
    running_sample = done_sample = ""
    for i in range(n):
        running = i % 7 == 0
        name = f"job-20260101T{(i % 86400):06d}-{i:06x}"
        job = jobs / name
        job.mkdir()
        (job / "request.json").write_text(json.dumps({
            "agent": "bench-agent", "resolved_model_id": "bench-model", "task_mode": "implementation",
            "workdir": f"/tmp/bench/repo-{i % 20}", "task_type": "code",
        }), encoding="utf-8")
        if running:
            running_sample = name
            status = {"state": "running", "pid": 1, "started_at": 1.0 * i}
        else:
            done_sample = name
            status = {"state": "done", "rc": 0, "reason": None,
                      "started_at": 1.0 * i, "finished_at": 2.0 * i, "duration_s": 1.0 * i}
            (job / "result.json").write_text(json.dumps({
                "job_id": name, "status": "ok", "rc": 0, "reason": None, "answer": answer,
            }), encoding="utf-8")
        (job / "status.json").write_text(json.dumps(status), encoding="utf-8")
        (job / "stdout.txt").write_text("synthetic progress\n" * 20, encoding="utf-8")
        (job / "stderr.txt").write_text("synthetic diagnostic\n", encoding="utf-8")
        (wrap / f"{name}.meta.json").write_text(json.dumps(
            {"claude_session_id": "bench-session", "label": f"bench-{i}"}), encoding="utf-8")
    return jobs, running_sample, done_sample


def make_fake_hw(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir()
    hw = bin_dir / "hw-run"
    hw.write_text(FAKE_HW_RUN, encoding="utf-8")
    hw.chmod(0o755)
    return bin_dir


def env_for(root: Path, jobs: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HW_RUN_JOBS"] = str(jobs)
    env["XDG_STATE_HOME"] = str(root / "state")
    env["HOME"] = str(root)
    env["CLAUDE_CODE_SESSION_ID"] = "bench-session"
    # PATH только с фейковым hw-run и системными утилитами: настоящий hw-run
    # (например, в ~/.local/bin) в замер попасть не должен.
    env["PATH"] = f"{root / 'bin'}:/usr/bin:/bin"
    return env


def wall_time(env: dict[str, str], argv: list[str]) -> float:
    started = time.perf_counter()
    subprocess.run([sys.executable, str(VIEW_SCRIPT), *argv],
                   env=env, capture_output=True, check=True, timeout=300)
    return time.perf_counter() - started


def _load_module(name: str):
    """Модуль просмотрщика как соседа по каталогу scripts (импорт hw_run_classify).
    Путь остаётся в sys.path до конца процесса-замера: hw_run_view импортирует
    соседа лениво."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, VIEW_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(VIEW_SCRIPT.parent))
    spec.loader.exec_module(module)
    __import__("hw_run_classify")  # одинаково исключаем импорт из пика каждого случая
    return module


def _with_env(env: dict[str, str]):
    """Временная подмена окружения (пути и сессия) с восстановлением."""
    import contextlib
    keys = ("HW_RUN_JOBS", "XDG_STATE_HOME", "HOME", "CLAUDE_CODE_SESSION_ID", "PATH")

    @contextlib.contextmanager
    def applied():
        saved = {key: os.environ.get(key) for key in keys}
        os.environ.update({key: env[key] for key in keys})
        try:
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return applied()


def peak_memory(env: dict[str, str], argv: list[str]) -> int:
    """Пик аллокаций python в процессе просмотрщика: stdout перехватывается,
    main вызывается как из CLI."""
    with _with_env(env):
        module = _load_module("hw_run_view_bench")
        tracemalloc.start()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = module.main(argv)
                if rc != 0:
                    raise RuntimeError(f"view exited with code {rc}")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return peak


def profile_once(env: dict[str, str], argv: list[str]) -> None:
    import cProfile
    import pstats
    with _with_env(env):
        module = _load_module("hw_run_view_prof")
        profiler = cProfile.Profile()
        with contextlib.redirect_stdout(io.StringIO()):
            profiler.runcall(module.main, argv)
        pstats.Stats(profiler).sort_stats("cumulative").print_stats(18)


def main() -> None:
    global VIEW_SCRIPT
    parser = argparse.ArgumentParser()
    parser.add_argument("sizes", nargs="*", type=int, default=[50, 500, 2000])
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--view-script", type=Path, default=VIEW_SCRIPT)
    args = parser.parse_args()
    VIEW_SCRIPT = args.view_script.resolve()
    if any(n < 2 for n in args.sizes):
        parser.error("N должно быть не меньше 2 (running и done)")
    sizes = args.sizes or [50, 500, 2000]

    print(f"{'подкоманда':<10} {'N':>5} {'медиана, с':>12} {'память, МиБ':>13}")
    with tempfile.TemporaryDirectory(prefix="hw-run-bench-") as tmp:
        root = Path(tmp)
        make_fake_hw(root)
        env_probe = env_for(root, root / "jobs")
        which = subprocess.run(["sh", "-c", "command -v hw-run"], env=env_probe,
                               capture_output=True, text=True)
        if not (which.returncode == 0 and str(root / "bin") in which.stdout):
            raise SystemExit("фейковый hw-run не на PATH — замер прерван")
        for n in sizes:
            size_root = root / f"n{n}"
            size_root.mkdir()
            jobs, running_sample, done_sample = make_jobs(size_root, n)
            # bin с фейковым hw-run общий для всех размеров
            env = env_for(size_root, jobs)
            env["PATH"] = f"{root / 'bin'}:/usr/bin:/bin"
            cases = [["list"], ["status", running_sample], ["status", done_sample],
                     ["result", running_sample], ["result", done_sample]]
            for argv in cases:
                times = [wall_time(env, argv) for _ in range(RUNS)]
                median = statistics.median(times)
                peak = peak_memory(env, argv)
                name = argv[0] if len(argv) == 1 else f"{argv[0]} ({'running' if argv[1] == running_sample else 'done'})"
                print(f"{name:<18} {n:>5} {median:>12.3f} {peak / (1024 * 1024):>13.2f}")
            if args.profile:
                for argv in cases:
                    print(f"\n=== cProfile {argv[0]} N={n} ===")
                    profile_once(env, argv)


if __name__ == "__main__":
    main()
