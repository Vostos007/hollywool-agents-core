#!/usr/bin/env python3
"""gbrain_mirror_prune — прополка наборов локального зеркала gbrain (#197, из #196).

Ночной mirror.sh кладёт набор в /srv/gbrain-mirror/<ГГГГММДДTЧЧММССZ>/ и
переводит ссылку current. Скрипт оставляет последние KEEP (7) наборов и тот,
на который указывает current; остальные наборы удаляются (это выгрузки, они
пересоздаются каждую ночь). Трогаются только каталоги с именем-временем
верхнего уровня; ссылки и прочие файлы не трогаются.

Отказ без удаления (код 1): каталога нет, current отсутствует или указывает
не на набор этого каталога. `--dry-run` печатает план и ничего не меняет.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

DEFAULT_ROOT = "/srv/gbrain-mirror"
KEEP = 7
SET_NAME = re.compile(r"\d{8}T\d{6}Z")  # только fullmatch: `$` пропустил бы имя с \n в конце


class PruneError(Exception):
    pass


def plan(root: Path, keep: int) -> tuple[list[Path], list[Path]]:
    if not root.is_dir():
        raise PruneError(f"нет каталога зеркала {root}")
    current = root / "current"
    if not current.is_symlink():
        raise PruneError(f"{current} — не ссылка; без неё не понять, какой набор живой")
    target = Path(os.path.realpath(current))
    sets = sorted(p for p in root.iterdir()
                  if SET_NAME.fullmatch(p.name) and p.is_dir() and not p.is_symlink())
    if target.parent != Path(os.path.realpath(root)) or target.name not in {p.name for p in sets}:
        raise PruneError(f"current указывает не на набор зеркала: {target}")
    kept = set(p.name for p in sets[-keep:]) | {target.name}
    return [p for p in sets if p.name in kept], [p for p in sets if p.name not in kept]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Оставить последние наборы зеркала gbrain.")
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--keep", type=int, default=KEEP)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.keep < 1:
        print("gbrain-mirror-prune: --keep должен быть ≥ 1", file=sys.stderr)
        return 1
    try:
        kept, drop = plan(Path(args.root), args.keep)
    except PruneError as exc:
        print(f"gbrain-mirror-prune: {exc}", file=sys.stderr)
        return 1
    if not args.dry_run:
        root = Path(args.root)
        for path in drop:
            # current мог переключиться после плана: живой набор не удаляется никогда.
            live = os.path.realpath(root / "current") if (root / "current").is_symlink() else None
            if live is None or Path(live).name == path.name:
                print(f"gbrain-mirror-prune: current сменился во время прополки ({live}); "
                      "остановка без удаления", file=sys.stderr)
                return 1
            # Набор мог смениться после плана (TOCTOU): удаляется только по-прежнему
            # настоящий каталог-набор; ссылку или исчезнувший путь не трогаем.
            if path.is_symlink() or not path.is_dir():
                print(f"gbrain-mirror-prune: {path.name} изменился после плана; "
                      "остановка без удаления", file=sys.stderr)
                return 1
            try:
                shutil.rmtree(path)
            except OSError as exc:
                print(f"gbrain-mirror-prune: {path.name} не удалён: "
                      f"{exc.strerror or type(exc).__name__}", file=sys.stderr)
                return 1
    verb = "удалить" if args.dry_run else "удалено"
    print(f"gbrain-mirror-prune: оставлено {len(kept)}, {verb} {len(drop)}"
          + (": " + ", ".join(p.name for p in drop) if drop else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
