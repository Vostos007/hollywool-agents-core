#!/usr/bin/env bash
# HW work: корневой таймер догона cgroup-делегирования раннеров CI. Раз в 10 минут повторяет
# runner-cgroup-delegate.sh --apply, пока все раннеры не станут OK (или FAIL), и сам выключается.
# Без --apply: показывает, что будет поставлено, sha256 закреплённой копии и состояние таймера. Ничего не меняет.
# С --apply: кладёт ЗАКРЕПЛЁННУЮ копию runner-cgroup-delegate.sh (install -m 0755 -o root -g root) и обёртку
# в /usr/local/libexec/hw-runner-cgroup-delegate/, юниты hw-runner-cgroup-delegate.service/.timer в
# /etc/systemd/system/, daemon-reload, enable --now таймера, проверка чтением. Таймер исполняет только копию:
# новая версия runner-cgroup-delegate.sh из main сама не исполняется, нужен повторный --apply владельца.
# Самовыключение: обёртка разбирает строки "== итог:"; нет "занят" и "unknown" (или есть FAIL, или нет итога) -> disable --now.
# Обёртка берёт flock -n на /var/lib/hw-root-apply/lock (как ручной hw-root-apply): занято -> пропуск, выход 0.
# Созданные пути: /var/lib/hw-root-apply/runner-cgroup-delegate-timer.created (по одному на строку, дописывается).
# Откат: sudo hw-root-apply runner-cgroup-delegate-timer-rollback --apply
set -uo pipefail
APPLY=0
case "${1:-}" in
  "") ;;
  --apply) APPLY=1 ;;
  *) echo "Единственный аргумент: --apply" >&2; exit 2 ;;
esac
SRC_DIR=$(cd "$(dirname "$0")" && pwd)
# Подмена корня путей — только для тестов и только вне root-клона /var/lib/hw-root-apply.
R=""
case "$SRC_DIR" in /var/lib/hw-root-apply/*) ;; *) R="${HW_TIMER_TEST_ROOT:-}" ;; esac
LIBEXEC="$R/usr/local/libexec/hw-runner-cgroup-delegate"
COPY="$LIBEXEC/runner-cgroup-delegate.sh"
WRAP="$LIBEXEC/run-and-disable.sh"
SVC="$R/etc/systemd/system/hw-runner-cgroup-delegate.service"
TMR="$R/etc/systemd/system/hw-runner-cgroup-delegate.timer"
CREATED="$R/var/lib/hw-root-apply/runner-cgroup-delegate-timer.created"
TIMER=hw-runner-cgroup-delegate.timer

[ -f "$SRC_DIR/runner-cgroup-delegate.sh" ] || { echo "FAIL: нет $SRC_DIR/runner-cgroup-delegate.sh" >&2; exit 1; }

WRAP_BODY='#!/usr/bin/env bash
# Обёртка таймера: запускает закреплённую копию --apply и выключает таймер, когда догонять нечего.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
LOCK=@LOCK@
# Общая блокировка с ручным hw-root-apply: занято -> пропуск, таймер остаётся.
exec 9>>"$LOCK" || { echo "FAIL: нет блокировки $LOCK"; exit 1; }
if ! flock -n 9; then echo "ручной запуск идёт, пропуск"; exit 0; fi
OUT=$(mktemp) || exit 1
trap '"'"'rm -f "$OUT"'"'"' EXIT
"$HERE/runner-cgroup-delegate.sh" --apply 2>&1 | tee "$OUT"
rc=${PIPESTATUS[0]}
sect=$(sed -n "/^== итог:/,\$p" "$OUT")
if [ -z "$sect" ]; then
  echo "сбой без итога rc=$rc, таймер выключен, нужен ручной разбор"
  systemctl disable --now hw-runner-cgroup-delegate.timer || exit 1
  exit "$rc"
fi
val() { printf "%s\n" "$sect" | grep -F -- "$1" | head -n1 | sed "s/^[^:]*:[[:space:]]*//"; }
fail=$(val "   FAIL:"); busy=$(val "занят (повтори"); unk=$(val "unknown (повтори")
if [ -n "$fail" ] && [ "$fail" != "-" ]; then why=FAIL
elif [ "${busy:--}" = "-" ] && [ "${unk:--}" = "-" ]; then why=OK
else echo "есть занят/unknown, таймер остаётся"; exit "$rc"; fi
echo "итог $why: выключаю таймер"
systemctl disable --now hw-runner-cgroup-delegate.timer || exit 1
exit "$rc"
'
SVC_BODY="[Unit]
Description=Догон cgroup-делегирования раннеров CI (закреплённая копия)

[Service]
Type=oneshot
TimeoutStartSec=900
ExecStart=/usr/local/libexec/hw-runner-cgroup-delegate/run-and-disable.sh
"
TMR_BODY="[Unit]
Description=Догон cgroup-делегирования раннеров CI

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
"
WRAP_BODY=${WRAP_BODY//@LOCK@/$R/var/lib/hw-root-apply/lock}
sha() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }
SRC_SHA=$(sha "$SRC_DIR/runner-cgroup-delegate.sh")
WRAP_SHA=$(printf '%s' "$WRAP_BODY" | sha256sum | cut -d' ' -f1)
SVC_SHA=$(printf '%s' "$SVC_BODY" | sha256sum | cut -d' ' -f1)
TMR_SHA=$(printf '%s' "$TMR_BODY" | sha256sum | cut -d' ' -f1)

state() { echo "   таймер: enabled=$(systemctl is-enabled "$TIMER" 2>/dev/null || true) active=$(systemctl is-active "$TIMER" 2>/dev/null || true)"; }
echo "== сейчас:"; state
echo "   закреплённая копия: sha256=$SRC_SHA -> $COPY (установлена: $(sha "$COPY"))"
if [ "$APPLY" = 0 ]; then
  echo "== сухой прогон. Будет: $COPY, $WRAP, $SVC, $TMR, daemon-reload, enable --now $TIMER."
  echo "== Применить: sudo hw-root-apply runner-cgroup-delegate-timer --apply"
  exit 0
fi

put() { # <режим> <путь> <источник>
  local mode=$1 dst=$2 src=$3
  mkdir -p "$(dirname "$dst")" "$(dirname "$CREATED")" || return 1
  grep -qxF "$dst" "$CREATED" 2>/dev/null || echo "$dst" >> "$CREATED" || return 1
  install -m "$mode" -o root -g root "$src" "$dst"
}
TMP=$(mktemp -d) || { echo "FAIL: mktemp"; exit 1; }
trap 'rm -rf "$TMP"' EXIT
printf '%s' "$WRAP_BODY" > "$TMP/wrap"; printf '%s' "$SVC_BODY" > "$TMP/svc"; printf '%s' "$TMR_BODY" > "$TMP/tmr"
bash -n "$TMP/wrap" || { echo "FAIL: bash -n обёртки"; exit 1; }
put 0755 "$COPY" "$SRC_DIR/runner-cgroup-delegate.sh" && put 0755 "$WRAP" "$TMP/wrap" \
  && put 0644 "$SVC" "$TMP/svc" && put 0644 "$TMR" "$TMP/tmr" || { echo "FAIL: установка файлов"; exit 1; }
systemctl daemon-reload || { echo "FAIL: daemon-reload"; exit 1; }
systemctl enable --now "$TIMER" || { echo "FAIL: enable --now $TIMER"; exit 1; }

RC=0
chk() { if [ "$(sha "$2")" = "$3" ]; then echo "OK: $1 sha256=$3"; else echo "FAIL: $1 sha256 не совпал"; RC=1; fi; }
chk копия "$COPY" "$SRC_SHA"; chk обёртка "$WRAP" "$WRAP_SHA"; chk service "$SVC" "$SVC_SHA"; chk timer "$TMR" "$TMR_SHA"
[ "$(systemctl is-enabled "$TIMER" 2>/dev/null || true)" = enabled ] && echo "OK: is-enabled" || { echo "FAIL: is-enabled"; RC=1; }
[ "$(systemctl is-active "$TIMER" 2>/dev/null || true)" = active ] && echo "OK: is-active" || { echo "FAIL: is-active"; RC=1; }
echo "== после:"; state
exit $RC
