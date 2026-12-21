#!/bin/bash
# Обновление исполняющей копии hollywool-agents (её симлинки ставит install/bootstrap.sh):
#   install/update_exec_copy.sh [путь]     (по умолчанию $AGENTS_HOME, иначе ~/.agents)
# fetch origin main, затем checkout --detach origin/main. Отказ, если в копии есть
# незакоммиченные правки отслеживаемых файлов, есть коммиты вне origin/main (код 3) или
# checkout затронул бы локальные игнорируемые файлы (код 4): молча затирать нельзя. Не git-копия - код 2.
set -euo pipefail

copy="${1:-${AGENTS_HOME:-$HOME/.agents}}"
copy="$(realpath -m "$copy")"

# Копия — только если путь и есть корень work tree (не вложенный каталог чужого репо).
toplevel="$(git -C "$copy" rev-parse --show-toplevel 2>/dev/null)" || {
  echo "update_exec_copy: $copy - не git-копия" >&2
  exit 2
}
if [ "$(realpath "$toplevel")" != "$copy" ]; then
  echo "update_exec_copy: $copy - не git-копия" >&2
  exit 2
fi
if [ -n "$(git -C "$copy" status --porcelain --untracked-files=no)" ]; then
  echo "update_exec_copy: копия $copy грязная (есть правки отслеживаемых файлов); обновление отменено" >&2
  exit 3
fi

before="$(git -C "$copy" rev-parse --short HEAD)"
git -C "$copy" fetch -q origin main
# Локальные коммиты, которых нет в origin/main, после checkout --detach остались бы без ссылки.
if ! git -C "$copy" merge-base --is-ancestor HEAD origin/main; then
  echo "update_exec_copy: в копии $copy есть коммиты, которых нет в origin/main; обновление отменено" >&2
  exit 3
fi
# --no-overwrite-ignore: игнорируемый локальный файл, ставший отслеживаемым в origin/main, не затирается.
git -C "$copy" checkout -q --detach --no-overwrite-ignore origin/main || {
  echo "update_exec_copy: checkout отменён (локальные игнорируемые файлы мешают); копия не изменена" >&2
  exit 4
}
echo "update_exec_copy: $copy $before -> $(git -C "$copy" rev-parse --short HEAD) (origin/main, detached)"
