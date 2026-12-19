#!/usr/bin/env bash
# Длинный заём памяти тем же следящим возвратом, что и memory-burst.
# Откат: sudo hw-root-apply memory-burst-rollback --apply
# Заявку с длительностью пишет CLI: orca host mem hold --for|--until.
set -euo pipefail
case "$#:${1:-}" in
  0:) action=preview ;;
  1:--apply) action=request ;;
  *) printf 'usage: memory-hold [--apply]\n' >&2; exit 2 ;;
esac
owner="${SUDO_USER:-}"
if [ -z "$owner" ]; then
  printf 'memory-hold: нужен запуск через sudo\n' >&2; exit 1
fi
# Дом вызывающего и есть AGENTS_HOME; под sudo переменная не переживает env_reset.
# The channel rejects the account tools by name, so the home comes from the tilde expansion.
home=$(eval echo "~$owner")
if [ "${home#/}" = "$home" ] || [ ! -d "$home" ]; then
  printf 'memory-hold: не найден дом %s\n' "$owner" >&2; exit 1
fi
request="$home/.config/orca/host-mem-request.json"
if [ -L "$request" ] || [ ! -f "$request" ]; then
  printf 'memory-hold: нет обычной заявки %s — её пишет orca host mem hold\n' "$request" >&2
  exit 4
fi
if [ "$(stat -c %U -- "$request")" != "$owner" ]; then
  printf 'memory-hold: заявка принадлежит не %s\n' "$owner" >&2; exit 4
fi
if [ "$(stat -c %a -- "$request")" != 600 ]; then
  printf 'memory-hold: режим заявки не 600\n' >&2; exit 4
fi
age=$(( $(date +%s) - $(stat -c %Y -- "$request") ))
if [ "$age" -gt 120 ] || [ "$age" -lt 0 ]; then
  printf 'memory-hold: заявка не свежая (%ss)\n' "$age" >&2; exit 4
fi
seconds=$(head -c 32 -- "$request" | tr -d '[:space:]')
if ! [[ "$seconds" =~ ^[0-9]{1,5}$ ]]; then
  printf 'memory-hold: в заявке не число секунд\n' >&2; exit 4
fi
if [ "$seconds" -lt 60 ] || [ "$seconds" -gt 86400 ]; then
  printf 'memory-hold: срок вне 60..86400 секунд\n' >&2; exit 4
fi
rc=0
/usr/bin/python3 -IB "${BASH_SOURCE[0]%/*}/hw_memory_burst.py" "$action" --seconds "$seconds" || rc=$?
if [ "$rc" -eq 0 ] && [ "$action" = request ]; then
  rm -f -- "$request"
fi
exit "$rc"
