#!/usr/bin/env bash
# Rollback for memory-burst. Dry run prints state; --apply starts the safe drain now.
set -euo pipefail
case "$#:${1:-}" in
  0:) action=status ;;
  1:--apply) action=revoke ;;
  *) printf 'usage: memory-burst-rollback [--apply]\n' >&2; exit 2 ;;
esac
dir=/run/hw-memory-burst
pinned=$dir/restore.py
if [[ -L "$dir" || -L "$pinned" ]] ||
    [[ -e "$dir" && ( ! -d "$dir" || "$(/usr/bin/stat -c '%u:%a' -- "$dir")" != '0:700' ) ]]; then
  printf 'memory-burst: unsafe recovery directory or copy\n' >&2
  exit 1
fi
if [[ ! -f "$pinned" ]]; then
  if [[ -e "$dir/lease.json" ]]; then
    printf 'memory-burst: missing pinned recovery copy; inspect root state\n' >&2
    exit 1
  fi
  printf '{"phase":"idle"}\n'
  exit 0
fi
if [[ "$(/usr/bin/stat -c '%u:%a' -- "$pinned")" != '0:700' ]]; then
  printf 'memory-burst: unsafe recovery copy ownership or mode\n' >&2
  exit 1
fi
exec /usr/bin/python3 -IB "$pinned" "$action"
