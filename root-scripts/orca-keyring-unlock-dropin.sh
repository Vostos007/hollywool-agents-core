#!/usr/bin/env bash
# HW work: юнит orca-keyring-unlock.service не должен уходить молча после неудач:
# drop-in даёт автоперезапуск при сбое (Restart=on-failure, RestartSec=10 гасит темп,
# StartLimitIntervalSec=0 — редкий crash-loop не гасит восстановление насовсем).
# Без --apply: показывает текущее состояние и что изменит. Ничего не меняет.
# С --apply: пишет /etc/systemd/system/orca-keyring-unlock.service.d/10-restart-replace.conf
# (mktemp в каталоге drop-in, 0644, mv на место), делает daemon-reload и проверяет чтением
# (файл существует, обычный, не симлинк, содержимое совпадает байт-в-байт: cmp, а не
# cat — NUL в теле не признаётся «актуальным», круг 4, ревью job-20261229T190024-40428f, п.4).
# Базовый юнит обязан быть обычным непустым файлом (не симлинком, не /dev/null, не FIFO,
# не 0 байт — systemd считает пустой файл юнита маской, ревью job-20261229T182739-28a846, п.3).
# Чужой drop-in не перезаписывается — FAIL: первая строка файла обязана совпадать
# с нашей строкой managed-by байт-в-байт (cmp, не grep: NUL в первой строке не
# проходит, ревью job-20261229T182739-28a846, п.5). Через симлинк (файл, каталог .service.d, сам юнит, корень
# юнитов) не читается и не пишется — FAIL; группо-/мирно-записываемые каталоги и
# каталоги чужого владельца (не uid запускающего) — тоже FAIL.
# Для тестов (только без root): HW_TARGET_ROOT и HW_SYSTEMCTL подменяют корень юнитов и
# systemctl; в root-прогоне переменные игнорируются — всегда настоящие /etc/systemd/system
# и /usr/bin/systemctl (ревью job-20261229T154504, п.2).
# Откат (только наш файл; чужой drop-in не трогаем) — ОДНА команда sudo bash -ec:
# все проверки, удаление и перезапуск внутри одного корневого прогона с errexit,
# любая неувязка прерывает его до rm (круг 4, ревью job-20261229T190024-40428f, п.1;
# круг 3 job-20261229T182739-28a846, п.1). Доверие: /etc/systemd/system и
# .../orca-keyring-unlock.service.d — настоящие каталоги (-d и не симлинки),
# владелец uid 0, не записываемы группой/остальными (stat -c "%u %a", маска 022);
# 10-restart-replace.conf — обычный не-симлинк файл, владелец uid 0, без записи
# для группы/остальных (stat -c "%u %a", маска 022; P3 ревью
# job-20261229T192008-e73fc0), его первая строка байт-в-байт
# наша managed-by (cmp, не grep: NUL или обрезок не проходит). Сошлось — rm,
# пустой каталог убирается, только после успешного rm — daemon-reload и restart.
# Каждая проверка — отдельная команда: errexit не видит отказ первого операнда
# AND-списка, связка [ ... ] && [ ... ] пропустила бы чужой uid:
#   sudo bash -ec '
#   D=/etc/systemd/system
#   S=$D/orca-keyring-unlock.service.d
#   F=$S/10-restart-replace.conf
#   for d in "$D" "$S"; do
#     [ -d "$d" ]
#     [ ! -L "$d" ]
#     set -- $(stat -c "%u %a" "$d")
#     [ "$1" -eq 0 ]
#     [ $((8#$2 & 8#022)) -eq 0 ]
#   done
#   [ -f "$F" ]
#   [ ! -L "$F" ]
#   set -- $(stat -c "%u %a" "$F")
#   [ "$1" -eq 0 ]
#   [ $((8#$2 & 8#022)) -eq 0 ]
#   head -n 1 "$F" | cmp -s - <(printf "%s\n" "# managed-by: hollywool-agents orca-keyring-unlock-dropin")
#   rm -- "$F"
#   rmdir "$S" 2>/dev/null || true
#   systemctl daemon-reload && systemctl restart orca-keyring-unlock.service
#   '
set -uo pipefail
MANAGED='# managed-by: hollywool-agents orca-keyring-unlock-dropin'
TARGET_ROOT="${HW_TARGET_ROOT:-/etc/systemd/system}"
SYSTEMCTL="${HW_SYSTEMCTL:-systemctl}"
if [ "$(id -u)" -eq 0 ]; then
  # Root-прогон: подмены из окружения не принимаются, только настоящие пути.
  TARGET_ROOT=/etc/systemd/system
  SYSTEMCTL=/usr/bin/systemctl
fi
UNIT=orca-keyring-unlock.service
DIR="$TARGET_ROOT/$UNIT.d"
F="$DIR/10-restart-replace.conf"
CONF=$(cat <<'EOF'
# managed-by: hollywool-agents orca-keyring-unlock-dropin
[Unit]
# HW_ORCA_KEYRING_DROPIN_v1 — автоперезапуск юнита разблокировки keyring (30.12.2026):
# сбой разблокировки больше не гасит юнит насовсем, показатели Orca не выпадают молча.
# RestartSec=10 гасит темп повторов; StartLimitIntervalSec=0 — чтобы редкий crash-loop
# не отключил восстановление насовсем (ревью job-20261229T160935-7b80cf, п.3).
StartLimitIntervalSec=0

[Service]
Restart=on-failure
RestartSec=10
ExecStart=
ExecStart=/bin/sh -ec "exec /usr/bin/gnome-keyring-daemon --replace --foreground --components=secrets --control-directory=/run/user/997/keyring --unlock < %d/orca-login"
EOF
)

fail() { echo "FAIL: $1"; exit 1; }
state() {
  if [ -L "$F" ]; then echo "симлинк"
  elif [ -e "$F" ] && [ ! -f "$F" ]; then echo "не обычный файл"
  elif [ ! -e "$F" ]; then echo "нет"
  elif head -n 1 "$F" 2>/dev/null | cmp -s - <(printf '%s\n' "$MANAGED"); then
    if printf '%s\n' "$CONF" | cmp -s "$F" -; then echo "наш (актуален)"
    else echo "наш (устарел)"; fi
  else echo "чужой"; fi
}
safe_dir() {  # $1 — каталог: отказ, если симлинк, чужой владелец или записываем группой/остальными
  [ -L "$1" ] && fail "$1 — симлинк, отказ"
  [ -d "$1" ] || return 0
  local perms owner
  perms=$(stat -c %a "$1" 2>/dev/null) || fail "не прочитать права $1"
  [ $((8#$perms & 8#022)) -eq 0 ] || fail "$1 записываем группой/остальными (права $perms), отказ"
  owner=$(stat -c %u "$1" 2>/dev/null) || fail "не прочитать владельца $1"
  [ "$owner" = "$(id -u)" ] || fail "$1 принадлежит uid $owner, а не $(id -u), отказ"
}

# Каталоги проверяются до любого чтения и записи.
safe_dir "$TARGET_ROOT"
safe_dir "$DIR"
echo "== сейчас: drop-in $F — $(state)"
[ "${1:-}" = "--apply" ] || { echo "== сухой прогон. Применить: sudo hw-root-apply orca-keyring-unlock-dropin --apply"; exit 0; }
[ $# -eq 1 ] || { echo "Единственный аргумент: --apply" >&2; exit 2; }

if [ -L "$TARGET_ROOT/$UNIT" ]; then fail "юнит $TARGET_ROOT/$UNIT — симлинк, отказ"
fi
if [ ! -f "$TARGET_ROOT/$UNIT" ]; then
  fail "юнит $TARGET_ROOT/$UNIT не найден или не обычный файл — расширять нечего"
fi
if [ ! -s "$TARGET_ROOT/$UNIT" ]; then
  fail "юнит $TARGET_ROOT/$UNIT пуст (0 байт — systemd считает пустой файл юнита маской), расширять нечего"
fi
cur=$(state)
if [ "$cur" = "чужой" ] || [ "$cur" = "симлинк" ] || [ "$cur" = "не обычный файл" ]; then
  fail "существующий drop-in: $cur, не перезаписываю"
fi

mkdir -p "$DIR" || fail "не создать каталог $DIR"
chmod 0755 "$DIR" || fail "не выставить права 0755 на $DIR"
# после mkdir (мог появиться только сейчас) — тот же контракт доверия к каталогу
safe_dir "$DIR"
tmp=$(mktemp "$DIR/.10-restart-replace.conf.XXXXXX") || fail "mktemp в $DIR не удался"
printf '%s\n' "$CONF" > "$tmp" || { rm -f "$tmp"; fail "не записать $tmp"; }
chmod 0644 "$tmp" || { rm -f "$tmp"; fail "не выставить права 0644 на $tmp"; }
mv -f "$tmp" "$F" || { rm -f "$tmp"; fail "не переименовать в $F"; }

"$SYSTEMCTL" daemon-reload || fail "systemctl daemon-reload вернул ошибку"

now=$(state)
if [ "$now" != "наш (актуален)" ]; then fail "после применения drop-in: $now (ожидался «наш (актуален)»)"
fi
if [ -L "$F" ]; then fail "$F стал симлинком"; fi
echo "OK: drop-in установлен, daemon-reload выполнен, чтение совпало"
