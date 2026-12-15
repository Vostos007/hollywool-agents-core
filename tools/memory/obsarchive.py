#!/usr/bin/env python3
"""obsarchive — архив журнала наблюдений навыков: старое уходит в archive/,
ничего не удаляется (задача TruthSource #194).

Журнал: ~/.claude/skill-observations/observation-log/*.md и *.txt — по файлу на
наблюдение; у файла YAML-шапка между строками «---» со строкой
«date: YYYY-MM-DD»; нет шапки или даты — дата берётся из mtime файла.
Возраст файла — его дата; старше --days (по умолчанию 30) — кандидат в архив.
Подкаталоги журнала (например archive/) не просматриваются.

Подкоманды (scan по умолчанию):
  scan [--dir ЖУРНАЛ] [--days N]
      только чтение: всего файлов, старше N дней, без даты в шапке.
  apply [--dir ЖУРНАЛ] [--days N]
      перенести старшие в <журнал>/archive/ (catalog создаётся, если его ещё
      нет). Перед переносом — манифест снимка
      archive/.obsarchive-<метка>.json: имена, sha256, исходные mtime.
      Перенос — os.replace в той же файловой системе; с диска ничего не
      удаляется. Совпадение имени переносимого файла с прежним архивным —
      отказ всего apply до любых переносов: имена не перезаписываются.
      Манифест с такой меткой уже существует — тоже отказ.
  restore --dir ЖУРНАЛ --label МЕТКА
      вернуть файлы манифеста в журнал: проверка sha256 архивных копий и
      конфликт имён с журналом — отказ до любых переносов; возвращается
      побайтно, mtime восстанавливается из манифеста. Манифест остаётся.
  review [--dir ЖУРНАЛ] [--days N] [--out-dir D]
      ежемесячный разбор (TruthSource #193/#194; по умолчанию D =
      $XDG_STATE_HOME/hw-run/observation-archive). Снимок ВСЕХ записей верхнего
      уровня журнала (*.md и *.txt) в D/last.md: дата наблюдения, имя файла,
      первая непустая строка тела после шапки (не длиннее 160 знаков), свежие
      первыми. В D/last.json — всего, архивировано, метка снимка. Затем перенос
      старших --days тем же кодом, что apply (манифест, отказ при конфликте
      имён; переносятся *.md и *.txt). Отказ переноса — код 2, last.md всё равно
      записан с пометкой об отказе. Пустой журнал — код 0, «наблюдений нет».

Запуск: review — раз в месяц делом реестра (observation-archive; накопитель
observation-log из accumulators реестра) и вручную; scan/apply/restore —
вручную (координатор; разовый архив по решению владельца, #194). Гонок
с параллельным запуском структура не держит: проверка конфликтов делается до манифеста и до
любых переносов, прерванный apply доигрывается следующим apply, точка
возврата — restore по метке. Отказ — строка в stderr и код 2. Только stdlib.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

DEFAULT_DIR = "~/.claude/skill-observations/observation-log"
DEFAULT_DAYS = 30
DATE_RE = re.compile(r"^date:\s*(\d{4}-\d{2}-\d{2})\s*$")
MANIFEST_PREFIX = ".obsarchive-"
REVIEW_SUFFIXES = (".md", ".txt")  # разбор перечисляет и текстовые записи
SNIPPET_MAX = 160                  # первая строка тела в разборе — не длиннее


class ApplyRefused(Exception):
    """Перенос не выполнен: отказ до любых переносов либо точка возврата restore.
    moved/label — что успело переехать (для честного last.json разбора)."""

    def __init__(self, message: str, moved: int = 0, label: str | None = None):
        super().__init__(message)
        self.moved = moved
        self.label = label


def refuse(message: str):
    print(f"obsarchive: отказ: {message}", file=sys.stderr)
    sys.exit(2)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- дата наблюдения -----------------------------------------------------------------------------


def header_date(path: Path):
    """Дата из шапки (первая строка «---», до закрывающей «---», строка
    «date: YYYY-MM-DD»); нет шапки, даты или дата не разбирается — None."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        matched = DATE_RE.match(line)
        if matched:
            try:
                return datetime.strptime(matched.group(1), "%Y-%m-%d").date()
            except ValueError:
                return None  # дата в шапке неразборчива — как отсутствующая
    return None


def journal_files(directory: Path) -> list[Path]:
    """Верхний уровень журнала: *.md и *.txt, по алфавиту."""
    try:
        return sorted(p for p in directory.iterdir()
                      if p.name.endswith(REVIEW_SUFFIXES) and p.is_file())
    except OSError as exc:
        refuse(f"журнал {directory} не читается ({exc.strerror or type(exc).__name__})")


def entry_epoch(path: Path) -> tuple[float, bool]:
    """(метка возраста, есть ли дата в шапке). Нет даты в шапке — mtime."""
    date = header_date(path)
    if date is not None:
        return datetime(date.year, date.month, date.day).timestamp(), True
    try:
        return path.stat().st_mtime, False
    except OSError as exc:
        refuse(f"{path.name}: не читается ({exc.strerror or type(exc).__name__})")


# --- команды -------------------------------------------------------------------------------------


def cmd_scan(directory: Path, days: int) -> None:
    files = journal_files(directory)
    cutoff = time.time() - days * 86400
    old, undated = 0, 0
    for path in files:
        epoch, dated = entry_epoch(path)
        if not dated:
            undated += 1
        if epoch < cutoff:
            old += 1
    print(f"журнал наблюдений: всего {len(files)}, старше {days} дней {old}, "
          f"без даты в шапке {undated}")


def apply_moves(directory: Path, days: int) -> tuple[int, str | None, int]:
    """Перенос старших --days в <журнал>/archive/ одним снимком — общий код apply
    и review: манифест, отказ при конфликте имён, отказ до любых переносов.
    (перенесено, метка | None, всего файлов журнала)."""
    files = journal_files(directory)
    cutoff = time.time() - days * 86400
    moving = [p for p in files if entry_epoch(p)[0] < cutoff]
    total = len(files)
    if not moving:
        return 0, None, total
    archive = directory / "archive"
    try:
        taken = {entry.name for entry in os.scandir(archive)}
    except FileNotFoundError:
        taken = set()
    except OSError as exc:
        raise ApplyRefused(f"{archive} не читается ({exc.strerror or type(exc).__name__})") from exc
    clash = sorted(p.name for p in moving if p.name in taken)
    if clash:
        raise ApplyRefused(f"в archive/ уже лежат файлы с этими именами, имена не "
                           f"перезаписываются: {', '.join(clash)}; apply отменён до любых переносов")
    label = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    manifest_path = archive / f"{MANIFEST_PREFIX}{label}.json"
    if manifest_path.name in taken:
        raise ApplyRefused(f"манифест {manifest_path.name} уже существует; "
                           f"apply отменён до любых переносов")
    snapshot = []
    for path in moving:
        try:
            snapshot.append({"name": path.name, "sha256": sha256_of(path),
                             "mtime": path.stat().st_mtime})
        except OSError as exc:
            raise ApplyRefused(f"{path.name}: не читается ({exc.strerror or type(exc).__name__}); "
                               f"apply отменён до любых переносов") from exc
    try:
        archive.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps({"label": label, "days": days, "dir": str(directory),
                        "files": snapshot}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
    except OSError as exc:
        raise ApplyRefused(f"манифест {manifest_path.name} не записан "
                           f"({exc.strerror or type(exc).__name__}); "
                           f"apply отменён до любых переносов") from exc
    moved = 0
    for path in moving:
        try:
            os.replace(path, archive / path.name)
        except OSError as exc:
            raise ApplyRefused(f"перенос {path.name} не удался ({exc.strerror or type(exc).__name__}); "
                               f"перенесено {moved}, точка возврата — restore --label {label}",
                               moved=moved, label=label) from exc
        moved += 1
    return moved, label, total


def cmd_apply(directory: Path, days: int) -> None:
    try:
        moved, label, total = apply_moves(directory, days)
    except ApplyRefused as exc:
        refuse(str(exc))
    if label is None:
        print(f"журнал наблюдений: перенесено 0, осталось открытых {total}")
    else:
        print(f"журнал наблюдений: перенесено {moved} (метка {label}), "
              f"осталось открытых {total - moved}")


def cmd_restore(directory: Path, label: str) -> None:
    archive = directory / "archive"
    manifest_path = archive / f"{MANIFEST_PREFIX}{label}.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        refuse(f"манифест {manifest_path.name} не найден в {archive}")
    except (OSError, ValueError) as exc:
        refuse(f"манифест {manifest_path.name} не читается ({exc})")
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, list) or not files:
        refuse(f"в манифесте {manifest_path.name} нет списка файлов")
    plans = []
    for entry in files:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or Path(name).name != name \
                or not name.endswith(REVIEW_SUFFIXES):
            refuse(f"манифест {manifest_path.name}: подозрительное имя {name!r}")
        digest = entry.get("sha256") if isinstance(entry, dict) else None
        mtime = entry.get("mtime") if isinstance(entry, dict) else None
        if not isinstance(digest, str) or isinstance(mtime, bool) \
                or not isinstance(mtime, (int, float)):
            refuse(f"манифест {manifest_path.name}: запись {name} без sha256/mtime")
        source, target = archive / name, directory / name
        if target.exists():
            # apply мог упасть посреди переносов: запись, которая так и не уехала, лежит
            # в журнале с тем же sha256 и отсутствует в archive/ — она уже на месте.
            if not source.exists() and sha256_of(target) == digest:
                continue
            refuse(f"в журнале уже есть {name}; restore отменён до любых переносов")
        try:
            actual = sha256_of(source)
        except OSError:
            refuse(f"{name} нет в {archive}; restore отменён до любых переносов")
        if actual != digest:
            refuse(f"sha256 {name} в archive/ не совпал с манифестом; "
                   f"restore отменён до любых переносов")
        plans.append((name, float(mtime)))
    for name, mtime in plans:
        os.replace(archive / name, directory / name)
        try:
            os.utime(directory / name, (mtime, mtime))
        except OSError as exc:
            print(f"obsarchive: {name} возвращён, но mtime не выставлен ({exc})",
                  file=sys.stderr)
    print(f"журнал наблюдений: восстановлено {len(plans)}, уже на месте "
          f"{len(files) - len(plans)} (метка {label})")


# --- ежемесячный разбор (review) -----------------------------------------------------------------


def default_out_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or str(Path.home())) / ".local" / "state"
    return Path(base) / "hw-run" / "observation-archive"


def write_atomic(path: Path, text: str) -> None:
    """tmp + os.replace, права 0600 — как состояние hw-run: обрыв не оставит полфайла."""
    tmp = path.parent / f"{path.name}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def first_body_line(path: Path) -> str:
    """Первая непустая строка тела (после закрытой YAML-шапки, если она есть),
    обрезанная до SNIPPET_MAX знаков; нечитаемое тело — пустая строка."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    if lines and lines[0].strip() == "---":
        body = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body = lines[i + 1:]
                break
        if body is None:
            return ""  # шапка не закрыта — тела после шапки нет
        lines = body
    for line in lines:
        line = line.strip()
        if line:
            return line if len(line) <= SNIPPET_MAX else line[:SNIPPET_MAX - 1] + "…"
    return ""


def review_entries(directory: Path) -> list[dict]:
    """Все записи верхнего уровня журнала (*.md и *.txt), свежие первыми:
    дата наблюдения (шапка или mtime), имя файла, первая строка тела."""
    try:
        files = sorted(p for p in directory.iterdir()
                       if p.name.endswith(REVIEW_SUFFIXES) and p.is_file())
    except OSError as exc:
        refuse(f"журнал {directory} не читается ({exc.strerror or type(exc).__name__})")
    entries = []
    for path in files:
        epoch, _ = entry_epoch(path)
        entries.append({
            # дата наблюдения локальная — как и вся арифметика дат модуля (entry_epoch)
            "date": date.fromtimestamp(epoch).isoformat(),  # noqa: DTZ012
            "name": path.name,
            "line": first_body_line(path),
            "epoch": epoch,
        })
    entries.sort(key=lambda entry: entry["epoch"], reverse=True)
    return entries


def cmd_review(directory: Path, days: int, out_dir: Path) -> None:
    """Разбор для дела observation-archive: снимок всех записей в last.md/last.json,
    затем перенос старших --days по правилам apply. Отказ переноса — код 2,
    last.md остаётся записанным с пометкой об отказе."""
    entries = review_entries(directory)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        refuse(f"каталог разбора {out_dir} не создаётся ({exc.strerror or type(exc).__name__})")
    total = len(entries)
    header = f"журнал наблюдений: всего {total}"
    listing = "\n".join(f"- {entry['date']} {entry['name']}"
                        + (f" — {entry['line']}" if entry["line"] else "")
                        for entry in entries) or "наблюдений нет"

    def write_snapshot(note: str | None = None) -> None:
        text = f"{header}\n{listing}\n"
        if note:
            text += f"отказ: перенос не выполнен — {note}\n"
        write_atomic(out_dir / "last.md", text)

    def write_last_json(archived: int, label: str | None) -> None:
        write_atomic(out_dir / "last.json", json.dumps(
            {"total": total, "archived": archived, "label": label},
            ensure_ascii=False) + "\n")

    write_snapshot()
    if not entries:
        write_last_json(0, None)
        print("наблюдений нет")
        return
    try:
        moved, label, _ = apply_moves(directory, days)
    except ApplyRefused as exc:
        write_snapshot(str(exc))
        write_last_json(exc.moved, exc.label)
        refuse(str(exc))
    write_last_json(moved, label)
    print(f"журнал наблюдений: всего {total}, архивировано {moved}"
          + (f" (метка {label})" if label else "")
          + f"; разбор — {out_dir / 'last.md'}")


# --- CLI -----------------------------------------------------------------------------------------


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        prog="obsarchive.py",
        description="Архив журнала наблюдений: старое — в observation-log/archive/, "
                    "без удаления; review — ежемесячный разбор для дела реестра.")
    parser.add_argument("command", nargs="?", default="scan",
                        choices=("scan", "apply", "restore", "review"),
                        help="scan по умолчанию: только чтение")
    parser.add_argument("--dir", default=DEFAULT_DIR,
                        help=f"журнал наблюдений (по умолчанию {DEFAULT_DIR})")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help="возраст в днях, после которого файл — в архив (30)")
    parser.add_argument("--label", help="метка манифеста для restore")
    parser.add_argument("--out-dir", default=None,
                        help="куда класть разбор review (по умолчанию "
                             "$XDG_STATE_HOME/hw-run/observation-archive)")
    args = parser.parse_args(argv)
    if args.days <= 0:
        parser.error("--days: целое > 0")
    directory = Path(os.path.expanduser(args.dir))
    if args.command == "restore":
        if not args.label:
            parser.error("restore требует --label (см. archive/.obsarchive-*.json)")
        cmd_restore(directory, args.label)
    elif args.command == "apply":
        cmd_apply(directory, args.days)
    elif args.command == "review":
        out_dir = Path(os.path.expanduser(args.out_dir)) if args.out_dir else default_out_dir()
        cmd_review(directory, args.days, out_dir)
    else:
        cmd_scan(directory, args.days)


if __name__ == "__main__":
    main()
