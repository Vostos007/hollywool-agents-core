#!/usr/bin/env bash
# Rollback: sudo hw-root-apply memory-burst-rollback --apply
# Срок по умолчанию — 15 минут. Длинный срок: root-scripts/memory-hold.sh.
set -euo pipefail
case "$#:${1:-}" in
  0:) action=preview ;;
  1:--apply) action=request ;;
  *) printf 'usage: memory-burst [--apply]\n' >&2; exit 2 ;;
esac
exec /usr/bin/python3 -IB "${BASH_SOURCE[0]%/*}/hw_memory_burst.py" "$action" --seconds 900
