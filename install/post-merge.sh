#!/bin/sh
# git post-merge: после git pull основной копии переустановить записи хуков в настройках.
# Ставится install/register_hook.py --install-git-hook (симлинк .git/hooks/post-merge).
# Срабатывает и на fast-forward (`git pull --ff-only`). Только в основной копии: в дереве
# полосы переустановка перенацелила бы записи на временный чекаут.
# Не роняет слияние: ошибка переустановки - строка в stderr, код 0.
gd=$(git rev-parse --absolute-git-dir 2>/dev/null) || exit 0
cd_=$(cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P) || exit 0
[ "$gd" = "$cd_" ] || exit 0
root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
[ -f "$root/install/register_hook.py" ] || exit 0
python3 "$root/install/register_hook.py" >/dev/null 2>&1 \
  || echo "post-merge: install/register_hook.py не отработал - запусти его вручную" >&2
exit 0
