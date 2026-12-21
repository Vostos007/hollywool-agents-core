#!/usr/bin/env python3
"""Быстрый дневной прогон тестов для PR и push в main (решение владельца 09.12.2026).

Запускает:
1. Обязательный фиксированный `CORE_SMOKE` (быстрые тесты формы CI, хуков и установщиков).
2. Затронутые изменением тесты по статической карте `tools.test_select`.

Особенности:
- `manifest.yaml` исключается из входного списка diff, т.к. его целостность проверяет
  `guards/manifest_sha.py` за ~25с; обновление SHA не должно форсировать полный набор.
- Если `test_select` возвращает `full=true` (напр. правка `.github/` или `conftest.py`),
  дневной прогон НЕ запускает все 12 000 тестов: он запускает `CORE_SMOKE` + изменённые
  тестовые файлы и явно пишет `::notice`, что полный набор отложен на ночной `nightly.yml`.
- Отказ закрыт: отсутствие любого файла из `CORE_SMOKE`, сбой `git diff` или сбой
  `test_select` завершают шаг кодом 2 (красный check), а не пустым зелёным.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools import test_select  # noqa: E402

CORE_SMOKE = (
    "tests/test_ci_workflow_shape.py",
    "tests/test_block_heavy_tests_daytime.py",
    "tests/test_prompt_enhancer_hook.py",
    "tests/test_chat_headsup_hook.py",
    "install/tests/test_wire_chat_assist.py",
    "install/tests/test_wire_heavy_test_guard.py",
)

# Проверено отдельным быстрым гейтом guards (manifest_sha.py) — не форсируем full.
GUARDS_COVERED = frozenset({"manifest.yaml", "manifest.private.yaml"})

# Порог «широкого транзитивного графа»: если статическая карта задела больше этого
# числа тестовых файлов (напр. правка центрального `hw_run.py`), дневной прогон
# ограничивается `CORE_SMOKE` + изменёнными и прямыми тестами, а транзитивный хвост
# откладывается на ночной `nightly.yml`.
MAX_FAST_FILES = 20


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        print("warning: GITHUB_STEP_SUMMARY не записан", file=sys.stderr)


def _changed_files(base_ref: str) -> list[str]:
    if base_ref and set(base_ref) != {"0"}:
        if base_ref.startswith("-"):
            raise RuntimeError(f"недопустимое имя базы (начинается с '-'): {base_ref!r}")
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"],
            cwd=ROOT, capture_output=True, text=True,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"не удалось проверить коммит заданной базы {base_ref!r}")
        resolved = verify.stdout.strip()
        # Явно заданная база обязана существовать: молчаливый откат на HEAD~1 теряет файлы многокоммитного PR.
        for cmd in (
            ["git", "diff", "--name-only", f"{resolved}...HEAD"],
            ["git", "diff", "--name-only", resolved, "HEAD"],
        ):
            res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            if res.returncode == 0:
                return [line.strip() for line in res.stdout.splitlines() if line.strip()]
        raise RuntimeError(f"не удалось вычислить git diff от заданной базы {base_ref!r}")
    res = subprocess.run(["git", "diff", "--name-only", "HEAD~1", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    if res.returncode == 0:
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    raise RuntimeError("не удалось вычислить git diff от HEAD~1")


def _run_selector(files: list[str]):
    known = test_select.tracked(ROOT)
    all_known = list(dict.fromkeys([*known, *[p for p in files if (ROOT / p).is_file()]]))
    graph = test_select.Graph.build(ROOT, all_known)
    return graph.select([("M", p) for p in files])


def _direct_tests(filtered: list[str], selected_existing: set[str]) -> set[str]:
    """Изменённые тестовые файлы + прямые `test_<stem>.py` для изменённых модулей."""
    direct = {
        p for p in filtered
        if pathlib.Path(p).name.startswith("test_") and p.endswith(".py") and (ROOT / p).is_file()
    }
    stems = {
        pathlib.Path(p).stem
        for p in filtered
        if p.endswith(".py") and not pathlib.Path(p).name.startswith("test_")
    }
    if stems:
        expected_names = {f"test_{s}.py" for s in stems}
        for p in selected_existing:
            if pathlib.Path(p).name in expected_names:
                direct.add(p)
    return direct


def select_fast_targets(base_ref: str) -> tuple[list[str], str]:
    missing_smoke = [p for p in CORE_SMOKE if not (ROOT / p).is_file()]
    if missing_smoke:
        raise RuntimeError(f"отсутствуют обязательные smoke-тесты: {', '.join(missing_smoke)}")

    changed = _changed_files(base_ref)
    filtered = [p for p in changed if p not in GUARDS_COVERED]
    smoke_set = set(CORE_SMOKE)
    if not filtered:
        chosen = sorted(smoke_set)
        return chosen, f"Fast CI (только guards-файлы): запущен core smoke ({len(chosen)} файлов)"

    sel = _run_selector(filtered)
    if sel.full:
        changed_tests = _direct_tests(filtered, set())
        chosen = sorted(smoke_set | changed_tests)
        why = "; ".join(sel.why_full or ["full-trigger"])
        note = (
            f"Fast CI (полный набор отложен на ночной nightly): {why}; "
            f"запущено {len(chosen)} целевых+smoke файлов"
        )
        return chosen, note

    selected_existing = {p for p in sel.selected if (ROOT / p).is_file()}
    if len(selected_existing) > MAX_FAST_FILES:
        direct = _direct_tests(filtered, selected_existing)
        chosen = sorted(smoke_set | direct)
        note = (
            f"Fast CI (широкий граф: {len(selected_existing)} затронутых > {MAX_FAST_FILES}, "
            f"транзитивный хвост отложен на ночной nightly): запущено {len(chosen)} целевых+smoke файлов"
        )
        return chosen, note

    chosen = sorted(smoke_set | selected_existing)
    note = f"Fast CI: core smoke ({len(smoke_set)}) + затронутые ({len(selected_existing)}) = {len(chosen)} файлов"
    return chosen, note


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Быстрый дневной прогон тестов (core smoke + затронутые).")
    ap.add_argument("--base", default=os.environ.get("HW_CI_BASE_SHA", ""), help="Базовый SHA для git diff.")
    ap.add_argument("--dry-run", action="store_true", help="Только вывести список выбранных файлов.")
    args = ap.parse_args(argv)

    try:
        targets, note = select_fast_targets(args.base)
    except Exception as exc:
        print(f"::error title=Fast CI selector failed::{exc}", file=sys.stderr)
        return 2

    print(f"::notice title=Fast CI::{note}")
    _summary(f"### Fast CI\n{note}\n")
    if args.dry_run:
        for t in targets:
            print(t)
        return 0

    os.environ["PYTHONPATH"] = "."
    # Быстрый дневной прогон (единицы файлов, < 100 МБ RAM) не занимает тяжёлый слот hw_permit,
    # чтобы не стоять в очереди за чужими долгими прогонами.
    # Multiple packages may ship identically named tests. Keep all of them.
    batches = []
    occurrences = {}
    for target in targets:
        name = pathlib.Path(target).name
        index = occurrences.get(name, 0)
        if index == len(batches):
            batches.append([])
        batches[index].append(target)
        occurrences[name] = index + 1
    if not batches:
        return 2
    deadline = time.monotonic() + 600
    result = 0
    try:
        for batch in batches:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-c", os.devnull, "--rootdir", str(ROOT),
                 *batch, "-o", "faulthandler_timeout=180", "-q"],
                cwd=ROOT,
                timeout=max(0, deadline - time.monotonic()),
            )
            result = result or proc.returncode
        return result
    except subprocess.TimeoutExpired:
        print("::error title=Fast CI timeout::быстрый прогон превысил 600с", file=sys.stderr)
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
