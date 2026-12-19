#!/usr/bin/env bash
# HW work: откат runner-cgroup-delegate-timer. Выключает таймер и удаляет только пути из
# /var/lib/hw-root-apply/runner-cgroup-delegate-timer.created, затем daemon-reload.
# Без --apply: показывает, что будет удалено. Ничего не меняет. С --apply: disable --now, удаление, daemon-reload, проверка чтением.
# Откат отката: sudo hw-root-apply runner-cgroup-delegate-timer --apply
set -uo pipefail
APPLY=0
case "${1:-}" in
  "") ;;
  --apply) APPLY=1 ;;
  *) echo "Единственный аргумент: --apply" >&2; exit 2 ;;
esac
SRC_DIR=$(cd "$(dirname "$0")" && pwd)
R=""
case "$SRC_DIR" in /var/lib/hw-root-apply/*) ;; *) R="${HW_TIMER_TEST_ROOT:-}" ;; esac
CREATED="$R/var/lib/hw-root-apply/runner-cgroup-delegate-timer.created"
TIMER=hw-runner-cgroup-delegate.timer

echo "== будет удалено (из $CREATED):"
LIST=$(cat "$CREATED" 2>/dev/null || true)
if [ -n "$LIST" ]; then printf '   %s\n' $LIST; else echo "   -"; fi
if [ "$APPLY" = 0 ]; then
  echo "== сухой прогон. Применить: sudo hw-root-apply runner-cgroup-delegate-timer-rollback --apply"
  exit 0
fi
RC=0
systemctl disable --now "$TIMER" 2>/dev/null || echo "таймер уже выключен или не установлен"
KEEP=""
while IFS= read -r p; do
  [ -n "$p" ] || continue
  case "$p" in
    "$R"/usr/local/libexec/hw-runner-cgroup-delegate/*|"$R"/etc/systemd/system/hw-runner-cgroup-delegate.*) ;;
    *) echo "FAIL: путь вне ожидаемых, пропущен: $p"; RC=1; KEEP+="$p"$'\n'; continue ;;
  esac
  if [ -L "$p" ]; then echo "FAIL: симлинк, пропущен: $p"; RC=1; KEEP+="$p"$'\n'; continue; fi
  rm -f "$p" || { echo "FAIL: не удалён $p"; RC=1; KEEP+="$p"$'\n'; }
done <<< "$LIST"
rmdir "$R/usr/local/libexec/hw-runner-cgroup-delegate" 2>/dev/null || true
if [ -n "$LIST" ]; then
  if [ -z "$KEEP" ]; then rm -f "$CREATED"
  else # в списке остаются только неудалённые пути; атомарно, в том же каталоге
    printf '%s' "$KEEP" > "$CREATED.new" && mv -f "$CREATED.new" "$CREATED" || { echo "FAIL: не переписан $CREATED"; RC=1; }
  fi
fi
systemctl daemon-reload || { echo "FAIL: daemon-reload"; RC=1; }
while IFS= read -r p; do
  [ -n "$p" ] || continue
  if [ -e "$p" ]; then echo "FAIL: остался $p"; RC=1; else echo "OK: удалён $p"; fi
done <<< "$LIST"
exit $RC
