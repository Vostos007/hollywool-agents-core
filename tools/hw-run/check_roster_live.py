#!/usr/bin/env python3
"""Read-only native catalog audit. Never submits a prompt or starts a task."""
from __future__ import annotations

import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "orchestration"))
import model_registry
from model_registry import CATALOG_ID as ID  # одна грамматика id каталога — в реестре
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # один выбор уровня по умолчанию с запуском (#664, возврат Codex)

ROOT = Path(__file__).resolve().parents[2]
COMMANDS = {"pi": ["pi", "--list-models"], "opencode2": ["opencode2", "models"],
            "cursor-agent": ["cursor-agent", "models"], "agy": ["agy", "models"]}
CATALOG_TIMEOUT_S = 45
# Заметка 3 (PR-4a, круг 2): ожидание каталога срезами — флаг завершения замечается до
# таймаута. SIGTERM устанавливает либо раннер hw-run (hw_run._CLI_TERMINATED), либо свой
# обработчик standalone-запуска (main); без срезов proc.wait(timeout) продолжал бы ждать
# CLI до таймаута и после SIGTERM.
_TERMINATED = False


def _flag_terminated(_signum, _frame) -> None:
    global _TERMINATED
    _TERMINATED = True


def run_catalog(argv: list[str], timeout_s: float = CATALOG_TIMEOUT_S) -> tuple[str, str | None]:
    """(вывод программы, причина сбоя или None). Причина — короткая метка: exit_N, timeout,
    terminated (SIGTERM этому процессу или раннеру hw-run — группа запуска убита, ожидание
    не ждёт таймаута), not_found, os_error; текст ошибки программы наружу не идёт. Список пишется в обычный
    временный файл: Cursor обрывает каталог при выводе в PIPE. Единственный запуск программ
    для всех читателей каталогов (check_roster_live, models_stale_check, обзор моделей).
    Запуск в своей сессии, а таймаут убивает всю группу (возврат ревью 2): CLI мог породить
    дочерний процесс — он не остаётся жить после возврата шага."""
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                    start_new_session=True)
            pid_start = hw_run.start_ticks(proc.pid)
            try:
                deadline = time.monotonic() + timeout_s
                while True:  # срезами: флаг завершения виден до таймаута, не после него
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv[0], timeout_s)
                    try:
                        code = proc.wait(timeout=min(left, hw_run.POLL_S))
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if hw_run._CLI_TERMINATED or _TERMINATED:
                        hw_run._kill_group(proc, pid_start)
                        return "", "terminated"
            except subprocess.TimeoutExpired:
                hw_run._kill_group(proc, pid_start)
                return "", "timeout"
            except BaseException:
                hw_run._kill_group(proc, pid_start)
                raise
            if code:
                return "", f"exit_{code}"
            output.seek(0)
            return output.read().decode("utf-8", errors="replace"), None
    except FileNotFoundError:
        return "", "not_found"
    except OSError:
        return "", "os_error"


# Кэш моделей codex один на все версии программы: долгие сессии на старых версиях
# переписывают его своей client_version, и установленная версия его отвергает.
CODEX_REFRESH = ["codex", "debug", "models"]
CODEX_REFRESH_REASONS = frozenset({"cache_client_mismatch", "cache_date_expired"})


def read_codex_cache_refreshed(read, cache, version):
    """read(cache, version) -> (ids, meta). Кэш записан другой версией программы или устарел —
    установленная программа один раз обновляет его (`codex debug models`), и кэш читается
    снова теми же проверками. Обновление не удалось — прежний отказ, причина в meta.refresh.
    Версия программы не прочитана — обновления нет: повтор всё равно не примет кэш."""
    ids, meta = read(cache, version)
    if ids is None and version is not None and meta.get("reason") in CODEX_REFRESH_REASONS:
        _, failure = run_catalog(CODEX_REFRESH)
        if failure is None:
            ids, meta = read(cache, version)
        else:
            meta = {**meta, "refresh": failure}
    return ids, meta


def catalog_ids(cli: str, output: str) -> set[str]:
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    found = set()
    for line in output.splitlines():
        parts = line.split()
        if not parts or not ID.fullmatch(parts[0]):
            continue
        if cli == "pi":
            if len(parts) >= 3 and parts[0] != "provider":
                found.add(parts[0] + "/" + parts[1])
        elif cli == "cursor-agent":
            if len(parts) >= 3 and parts[1] == "-":
                found.add(parts[0])
        elif cli == "agy":
            if "\t" in line:
                found.add(parts[0])
        elif len(parts) == 1 and "/" in parts[0]:
            found.add(parts[0])
    return found


def roster_entries() -> list[dict]:
    data = yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))
    return [e for e in data["models"] if "hw_run" in e]


def check_entry(entry: dict, catalogs: dict[str, set[str]]) -> dict:
    block = model_registry.family_block(entry["hw_run"])
    cli = block["cli"]
    key = block["default_model"]
    spec = block["models"][key]
    efforts = spec.get("efforts") or {}
    model = spec.get("id", key)
    try:
        model = hw_run.resolve_plan(entry["id"])["resolved_model_id"]
    except hw_run.HwRunError:
        # Синтетические записи в тестах: та же функция уровня, что у запуска (#664).
        effort, _ = hw_run.default_effort_level(efforts, spec.get("default_effort"))
        if cli in ("agy", "cursor-agent"):
            model = spec.get("efforts", {}).get(effort, model)
    expected = set()
    for key, spec in block["models"].items():
        if cli in ("agy", "cursor-agent") and spec.get("efforts"):
            expected.update(spec["efforts"].values())
        else:
            expected.add(spec.get("id", key))
    if cli == "pi":
        expected = {block["provider"] + "/" + mid for mid in expected}
    return {"name": entry["id"], "cli": cli, "provider": block.get("provider", ""),
            "model": model, "missing": sorted(expected - catalogs.get(cli, set()))}


def main() -> int:
    global _TERMINATED
    _TERMINATED = False
    signal.signal(signal.SIGTERM, _flag_terminated)  # завершение по слову, не мгновенная смерть
    catalogs = {}
    failed = False
    for cli, argv in COMMANDS.items():
        output, failure = run_catalog(argv)
        if failure:
            print(f"{cli}: catalog ERROR ({failure})")
            failed = True
        else:
            catalogs[cli] = catalog_ids(cli, output)
            print(f"{cli}: catalog OK ({len(catalogs[cli])} ids)")
    for entry in roster_entries():
        cli = (entry.get("hw_run") or {}).get("cli")
        if cli not in COMMANDS:
            # hermes (issue #1124): каталога CLI нет, рецепт и деньги держит реестр —
            # живой проверки принадлежности не существует, строка не падает
            print(f"{entry['id']} | {cli} | - | - | нет команды каталога (реестр)")
            continue
        row = check_entry(entry, catalogs)
        status = "MISSING: " + ", ".join(row["missing"]) if row["missing"] else "YES"
        failed |= bool(row["missing"])
        print(f"{row['name']} | {row['cli']} | {row['provider']} | {row['model']} | {status}")
    print(f"checked {date.today().isoformat()}; catalog membership only, not live task acceptance")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
