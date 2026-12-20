#!/usr/bin/env bash
# HW_CLAUDE_SITE_PRIORITY_USER_v1 — приоритет процессора и память сайту hollywool.ru до 1 декабря
# (решение владельца 17.11: сайту приоритет CPU и защита памяти от вытеснения; тесты CI и агенты
# НЕ останавливаются, срок до 1 декабря, автовозврат 01.12 00:00 МСК).
# Уровень пользователя orca (rootless docker, user@997.service): без root. Системная часть —
# root-scripts/site-priority.sh (sudo hw-root-apply site-priority), см. ops/site-priority/README.md. Здесь:
#   user-priority.sh install   снять метку «выключено», закрепить копию и таймеры (сначала restore-таймер
#                              с проверкой is-active, потом keep) и один apply
#   user-priority.sh apply     веса и память: сайт CPUWeight=1000, cron 300; MemoryLow user.slice 8G,
#                              db 5G, app 2G, web/cron 256M. Чужие контейнеры и app.slice не трогаются.
#                              Есть метка «выключено» — ничего не меняет (код 0)
#   user-priority.sh restore   вернуть CPUWeight=100 и MemoryLow=0; ДО замка глушит keep-таймер и
#                              keep.service (зависший apply умирает и освобождает замок), при успехе
#                              ставит метку «выключено» и снимает restore-таймер (при сбое код 1,
#                              таймер остаётся; служба повторяет откат: Restart=on-failure)
#   user-priority.sh status    показать CPUWeight/MemoryLow тех же scope, состояние таймеров и метки
# apply/restore/install держат общий замок ${BASE_DIR}/lock (ожидание HW_LOCK_WAIT сек); apply сверяет
# срок повторно уже под замком: задержавшийся apply не пишет приоритет после restore.
# Каждый вызов docker/systemctl ограничен HW_TIMEOUT сек (истёк — WARN в журнал и сбой, как у отказа):
# зависший вызов не держит общий замок вечно.
# Повторные apply/install безопасны (keep держит значения: контейнер после перезапуска получает новый scope).
# Откат вручную: bash ~/.local/share/hw-site-priority/user-priority.sh restore
set -uo pipefail

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_DOCKER="docker"
HW_DATE="date"
HW_HOME="${HOME}"
HW_OFF_MARK="${HOME}/.local/share/hw-site-priority/disabled"
HW_NOW=""
HW_LOCK_WAIT=300
HW_TIMEOUT=3
# END HW PATHS

DEADLINE=1796072400   # 2026-11-30T21:00:00Z = 01.12 00:00 МСК: после этого apply ничего не делает
# контейнер:вес
SITE_CPU=(rufo-live-app:1000 rufo-live-db:1000 rufo-live-web:1000 rufo-live-cron:300)
# контейнер:защита памяти
SITE_LOW=(rufo-live-db:5G rufo-live-app:2G rufo-live-web:256M rufo-live-cron:256M)
BASE_DIR="${HW_HOME}/.local/share/hw-site-priority"
LOG="${BASE_DIR}/user-priority.log"
UNIT_DIR="${HW_HOME}/.config/systemd/user"
INSTALLED="${BASE_DIR}/user-priority.sh"
OFF_MARK="${HW_OFF_MARK}"                # метка «выключено restore»: apply под ней ничего не меняет
KEEP_TIMER=hw-site-priority-keep
RESTORE_TIMER=hw-site-priority-restore
KEEP_TIMEOUT=240                          # After locking: <=40 calls * (3s + 2s kill grace) = 200s < 240s < 300s timer.
RESTORE_TIMEOUT=1800                      # конечный предел для restore (обход контейнеров с обратным чтением)
mkdir -p "${BASE_DIR}"

log() { printf '%s %s\n' "$("${HW_DATE}" -u +%FT%TZ)" "$*" | tee -a "${LOG}"; }
# предел времени на каждый внешний вызов: WARN пишется сразу в файл журнала (не в stdout: show читают
# через $(...)), код выхода остаётся кодом timeout (124/137) — вызывающий обрабатывает его как сбой.
tmo() {
  local rc
  timeout --kill-after=2 "${HW_TIMEOUT}" "$@"; rc=$?
  case "${rc}" in 124|137) printf '%s WARN timeout %ss: %s\n' "$("${HW_DATE}" -u +%FT%TZ)" "${HW_TIMEOUT}" "$*" >> "${LOG}" ;; esac
  return "${rc}"
}
scope_of() { local id; id="$(tmo "${HW_DOCKER}" inspect -f '{{.Id}}' "$1")" || return 1; echo "docker-${id}.scope"; }
show() { tmo "${HW_SYSTEMCTL}" --user show -p "$1" --value "$2" 2>/dev/null; }
setw() { tmo "${HW_SYSTEMCTL}" --user set-property --runtime "$@" >/dev/null 2>&1 || { local rc=$?; bad=1; log "WARN set $*"; return "${rc}"; }; }
# остановка/снятие юнита: обычный отказ (юнита нет) допустим, истёкший предел времени — сбой
stop_unit() {
  local rc
  tmo "${HW_SYSTEMCTL}" --user "$@" >/dev/null 2>&1; rc=$?
  case "${rc}" in 124|137) log "FAIL timeout: ${HW_SYSTEMCTL} --user $*"; return 1 ;; esac
  return 0
}
declare -A scopes=()  # One cached scope per container per pass; call scope_ok in the parent shell.
scope_ok() {  # имя -> scope; контейнер не запущен -> WARN в журнал, код 1
  [[ -v scopes[$1] ]] || scopes[$1]="$(scope_of "$1")"
  s=${scopes[$1]}
  [ -n "${s}" ] || { log "WARN $1: контейнер не запущен — пропуск"; return 1; }
}
# "8G" -> байты (K/M/G/T = 1024-ичные, как в systemd); число и infinity -> как есть; прочее -> сбой.
to_bytes() { local v=$1
  if [[ "${v}" =~ ^[0-9]+$ || "${v}" = infinity ]]; then echo "${v}"; return 0; fi
  if [[ "${v}" =~ ^([0-9]+)([KMGT])$ ]]; then
    local n=${BASH_REMATCH[1]} m=1
    case "${BASH_REMATCH[2]}" in K) m=1024 ;; M) m=$((1024*1024)) ;; G) m=$((1024*1024*1024)) ;; T) m=$((1024*1024*1024*1024)) ;; esac
    echo $(( n * m )); return 0
  fi
  return 1
}
# ожидали expected (может быть "5G"), получили got (из show: байты или infinity)
matches() {
  [ "$2" = "$1" ] && return 0
  local e; e="$(to_bytes "$1")" || return 1
  [ "$2" = "${e}" ]
}
# общий замок apply/restore/install: пересекаться нельзя (keep-apply не должен вернуть приоритет посреди restore)
acquire_lock() {
  exec 9>"${BASE_DIR}/lock"
  flock -w "${HW_LOCK_WAIT}" 9 || { log "FAIL замок ${BASE_DIR}/lock занят — ничего не делал"; exit 1; }
}
release_lock() { exec 9>&-; }

case "${1:-}" in
apply)
  now="${HW_NOW:-$("${HW_DATE}" -u +%s)}"
  if [ "${now}" -ge "${DEADLINE}" ]; then log "skip apply: срок истёк"; exit 0; fi
  acquire_lock
  # срок повторно уже под замком: apply, начатый до срока и задержавшийся замком, не пишет приоритет после restore
  now="${HW_NOW:-$("${HW_DATE}" -u +%s)}"
  if [ "${now}" -ge "${DEADLINE}" ]; then log "skip apply: срок истёк, пока ждал замок"; exit 0; fi
  # метку ставит успешный restore: apply, дошедший до замка уже после него, приоритет не возвращает
  if [ -f "${OFF_MARK}" ]; then log "skip apply: выключено restore (${OFF_MARK}) — ничего не меняю"; exit 0; fi
  bad=0
  for c in "${SITE_CPU[@]}"; do IFS=: read -r name w <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    cur="$(show CPUWeight "${s}")"
    [ "${cur}" = "${w}" ] || { setw "${s}" "CPUWeight=${w}"; log "cpu ${name}: ${cur:-?} -> ${w}"; }
  done
  for c in "${SITE_LOW[@]}"; do IFS=: read -r name v <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    cur="$(show MemoryLow "${s}")"
    matches "${v}" "${cur}" || { setw "${s}" "MemoryLow=${v}"; log "mem ${name}: ${cur:-?} -> ${v}"; }
  done
  cur="$(show MemoryLow user.slice)"
  matches 8G "${cur}" || { setw user.slice "MemoryLow=8G"; log "mem user.slice: ${cur:-?} -> 8G"; }
  # обратное чтение
  for c in "${SITE_CPU[@]}"; do IFS=: read -r name w <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    got="$(show CPUWeight "${s}")"
    [ "${got}" = "${w}" ] || { log "FAIL ${name}: CPUWeight=${got:-?}, ждали ${w}"; bad=1; }
  done
  for c in "${SITE_LOW[@]}"; do IFS=: read -r name v <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    matches "${v}" "$(show MemoryLow "${s}")" || { log "FAIL ${name}: MemoryLow=$(show MemoryLow "${s}"), ждали ${v}"; bad=1; }
  done
  matches 8G "$(show MemoryLow user.slice)" || { log "FAIL user.slice: MemoryLow=$(show MemoryLow user.slice), ждали 8G"; bad=1; }
  if [ "${bad}" = 0 ]; then log "OK apply"; fi
  exit "${bad}"
  ;;
restore)
  # СНАЧАЛА, ДО замка, глушим keep-таймер и его службу: остановка службы убивает зависший apply
  # (у него теперь есть и свой предел времени), и замок освобождается — restore не ждёт его бесконечно.
  # Истёкший предел остановки — сбой restore (обычный отказ, когда юнита нет, — нет).
  bad=0
  stop_unit stop "${KEEP_TIMER}.timer" || bad=1
  stop_unit stop "${KEEP_TIMER}.service" || bad=1
  stop_unit disable --now "${KEEP_TIMER}.timer" || bad=1
  acquire_lock
  for c in "${SITE_CPU[@]}"; do IFS=: read -r name w <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    setw "${s}" "CPUWeight=100"
  done
  for c in "${SITE_LOW[@]}"; do IFS=: read -r name v <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    setw "${s}" "MemoryLow=0"
  done
  setw user.slice "MemoryLow=0"
  # обратное чтение
  for c in "${SITE_CPU[@]}"; do IFS=: read -r name w <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    [ "$(show CPUWeight "${s}")" = 100 ] || { log "FAIL ${name}: CPUWeight=$(show CPUWeight "${s}"), ждали 100"; bad=1; }
  done
  for c in "${SITE_LOW[@]}"; do IFS=: read -r name v <<< "${c}"
    scope_ok "${name}" || { bad=1; continue; }
    [ "$(show MemoryLow "${s}")" = 0 ] || { log "FAIL ${name}: MemoryLow=$(show MemoryLow "${s}"), ждали 0"; bad=1; }
  done
  [ "$(show MemoryLow user.slice)" = 0 ] || { log "FAIL user.slice: MemoryLow=$(show MemoryLow user.slice), ждали 0"; bad=1; }
  if [ "${bad}" = 0 ]; then
    # метка «выключено» под замком: задержавшийся apply увидит её и не вернёт приоритет до срока.
    # Не записалась — это сбой restore: OK не объявляем, restore-таймер оставляем для повтора.
    if ! : > "${OFF_MARK}"; then log "FAIL метка ${OFF_MARK} не записалась — restore-таймер оставлен"; exit 1; fi
    # restore-таймер снимаем только при успехе: при сбое он остаётся и повторит откат (Restart=on-failure)
    stop_unit stop "${RESTORE_TIMER}.timer" || bad=1
    stop_unit disable --now "${RESTORE_TIMER}.timer" || bad=1
    if [ "${bad}" = 0 ]; then log "OK restore"; fi
  fi
  exit "${bad}"
  ;;
install)
  acquire_lock
  # включение снимает метку «выключено» под замком — до включения таймеров; не снялась — сбой
  if ! rm -f "${OFF_MARK}"; then log "FAIL метка ${OFF_MARK} не снимается — таймеры не включаю"; exit 1; fi
  mkdir -p "${BASE_DIR}" "${UNIT_DIR}"
  install -m 0700 "$(readlink -f "$0")" "${INSTALLED}"
  cat > "${UNIT_DIR}/${KEEP_TIMER}.service" <<EOF
[Unit]
Description=HW_CLAUDE_SITE_PRIORITY_USER_v1 keep: apply раз в 5 минут (новый scope после перезапуска контейнера)
[Service]
Type=oneshot
TimeoutStartSec=${KEEP_TIMEOUT}
ExecStart=/bin/bash ${INSTALLED} apply
EOF
  cat > "${UNIT_DIR}/${KEEP_TIMER}.timer" <<EOF
[Unit]
Description=HW_CLAUDE_SITE_PRIORITY_USER_v1 keep timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=1s
[Install]
WantedBy=timers.target
EOF
  cat > "${UNIT_DIR}/${RESTORE_TIMER}.service" <<EOF
[Unit]
Description=HW_CLAUDE_SITE_PRIORITY_USER_v1 restore (01.12 00:00 МСК)
StartLimitIntervalSec=0
[Service]
Type=oneshot
TimeoutStartSec=${RESTORE_TIMEOUT}
ExecStart=/bin/bash ${INSTALLED} restore
Restart=on-failure
RestartSec=300
EOF
  cat > "${UNIT_DIR}/${RESTORE_TIMER}.timer" <<EOF
[Unit]
Description=HW_CLAUDE_SITE_PRIORITY_USER_v1 restore timer
[Timer]
OnCalendar=2026-11-30 21:00:30 UTC
AccuracySec=1s
Persistent=true
[Install]
WantedBy=timers.target
EOF
  tmo "${HW_SYSTEMCTL}" --user daemon-reload || { log "FAIL daemon-reload"; exit 1; }
  # СНАЧАЛА таймер возврата и проверка, что он жив: не включился — приоритет остался бы без автовозврата
  tmo "${HW_SYSTEMCTL}" --user enable --now "${RESTORE_TIMER}.timer" || { log "FAIL enable ${RESTORE_TIMER}.timer"; exit 1; }
  tmo "${HW_SYSTEMCTL}" --user is-active -q "${RESTORE_TIMER}.timer" || { log "FAIL ${RESTORE_TIMER}.timer не активен"; exit 1; }
  # потом keep-таймер, затем один apply
  tmo "${HW_SYSTEMCTL}" --user enable --now "${KEEP_TIMER}.timer" || { log "FAIL enable ${KEEP_TIMER}.timer"; exit 1; }
  release_lock   # иначе сами себя заблокируем: apply берёт тот же замок
  "${INSTALLED}" apply
  ;;
status)
  for c in "${SITE_CPU[@]}"; do IFS=: read -r name w <<< "${c}"
    s="$(scope_of "${name}")" || { echo "${name}: контейнер не запущен"; continue; }
    echo "${name} (${s}): CPUWeight=$(show CPUWeight "${s}") MemoryLow=$(show MemoryLow "${s}")"
  done
  echo "user.slice: MemoryLow=$(show MemoryLow user.slice)"
  if [ -f "${OFF_MARK}" ]; then echo "выключено: есть (${OFF_MARK})"; else echo "выключено: нет"; fi
  for t in "${KEEP_TIMER}.timer" "${RESTORE_TIMER}.timer"; do
    if tmo "${HW_SYSTEMCTL}" --user is-active "${t}" >/dev/null 2>&1; then echo "${t}: active"; else echo "${t}: inactive"; fi
  done
  ;;
*) echo "usage: $0 install|apply|restore|status" >&2; exit 2 ;;
esac
