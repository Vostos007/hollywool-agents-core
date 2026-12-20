#!/usr/bin/env bash
# site-priority — HW work: процессор и память сайту hollywool.ru до 1 декабря (HW_CLAUDE_SITE_PRIORITY_v1).
# Решение владельца 17.11: сайту приоритет процессора и защита памяти от вытеснения; тесты CI и агенты
# НЕ останавливаются, срок до 1 декабря (автовозврат 01.12 00:00:30 МСК). Сайт — rootless docker
# пользователя orca (user.slice / user-997.slice / user@997.service); веса контейнеров внутри user@997
# ставит ~/.local/share/hw-site-priority/user-priority.sh (см. ops/site-priority/README.md).
# Этот скрипт — системная часть:
#   1) вес процессора (--runtime, до перезагрузки): user.slice CPUWeight=1000;
#   2) защита памяти от вытеснения (--runtime): MemoryLow=8G у user.slice, user-997.slice, user@997.service;
#   3) таймер возврата на 2026-11-30 21:00:30 UTC (01.12 00:00:30 МСК): закреплённая копия отката.
# Без --apply: сухой прогон (какие свойства поставит). С --apply: применить и прочитать обратно.
# Повторный --apply безопасен: прежние значения пишутся в состояние только при первом запуске, а
# существующий снимок проверяется целиком ДО изменений (то же правило, что в откате).
# Откат: sudo hw-root-apply site-priority-rollback --apply   (то же делает таймер в срок)
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_STATE_DIR="/var/lib/hw-root-apply/site-priority"
HW_UNIT_DIR="/etc/systemd/system"
HW_LIBEXEC="/usr/local/libexec/hw-site-priority"
HW_NOW=""
HW_LOCK_WAIT=900
# END HW PATHS

RESTORE_AT_EPOCH=1796072430            # 2026-11-30T21:00:30Z
RESTORE_AT_CAL="2026-11-30 21:00:30 UTC"
# юнит:вес
WEIGHTS=("user.slice:1000")
# юнит:защита памяти
LOWS=("user.slice:8G" "user-997.slice:8G" "user@997.service:8G")
STATE="${HW_STATE_DIR}/state"
TIMER=hw-site-priority-restore

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'site-priority: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
die() { printf 'FAIL: %s\n' "$*"; exit 1; }
now="${HW_NOW:-$(date -u +%s)}"
[ "${now}" -lt "${RESTORE_AT_EPOCH}" ] || die "срок приоритета (${RESTORE_AT_CAL}) уже прошёл — ничего не меняю"

# вес из systemd (учитывает drop-in и неактивные юниты); настоящий systemd 257 печатает число, idle или [not set]:
# число -> то же число, idle -> idle, прочее -> unset (= 100 по умолчанию).
# Сбой самого чтения — код 1: вызывающий решает, прерываться ли (подменять вес нельзя).
weight_now() { local v; v="$("${HW_SYSTEMCTL}" show -p CPUWeight --value "$1" 2>/dev/null)" || return 1; [[ "${v}" =~ ^[0-9]+$ || "${v}" = idle ]] && echo "${v}" || echo unset; }
# MemoryLow из systemd: число байт или infinity; не число и не infinity -> 0.
low_now() { local v; v="$("${HW_SYSTEMCTL}" show -p MemoryLow --value "$1" 2>/dev/null)" || return 1; [[ "${v}" =~ ^[0-9]+$ || "${v}" = infinity ]] && echo "${v}" || echo 0; }
loadstate() { "${HW_SYSTEMCTL}" show -p LoadState --value "$1" 2>/dev/null; }
loaded() { [ "$(loadstate "$1" || true)" = loaded ]; }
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

# известные юниты снимка (тот же список в site-priority-rollback.sh)
WEIGHT_UNITS=" user.slice "
LOW_UNITS=" user.slice user-997.slice user@997.service "
valid_weight() { [[ "$1" =~ ^([0-9]+|unset|idle)$ ]]; }
valid_low() { [[ "$1" =~ ^([0-9]+|infinity)$ ]]; }
# Целостность снимка (правило одинаково в site-priority.sh и site-priority-rollback.sh):
# ровно одна строка-маркер 'complete', и она последняя; каждая прочая строка ровно вида
# "weight|low <юнит> <значение>" (разделитель — ровно один пробел) с известным юнитом и значением по
# регулярке. Любое нарушение — FAIL-строка и код 1: вызывающий ничего не меняет, состояние и таймер сохраняет.
validate_state() {
  local file=$1 line no=0 marks=0 total kind unit val
  [ -s "${file}" ] || { echo "FAIL: состояние ${file} пустое — разберите вручную, ничего не менял"; return 1; }
  [ "$(wc -c < "${file}")" = "$(LC_ALL=C tr -d '\000' < "${file}" | wc -c)" ] || {
    echo "FAIL: в ${file} нулевой байт — разберите вручную, ничего не менял"; return 1; }
  total="$(awk 'END{print NR}' "${file}")" || { echo "FAIL: не прочитал ${file}"; return 1; }
  while IFS= read -r line || [ -n "${line}" ]; do
    no=$((no + 1))
    if [ "${line}" = complete ]; then
      marks=$((marks + 1))
      [ "${no}" = "${total}" ] || { echo "FAIL: маркер 'complete' не последней строкой в ${file} — разберите вручную, ничего не менял"; return 1; }
      continue
    fi
    [[ "${line}" =~ ^(weight|low)\ ([^[:space:]]+)\ ([^[:space:]]+)$ ]] || {
      echo "FAIL: неизвестная строка '${line}' в ${file} — разберите вручную, ничего не менял"; return 1; }
    kind=${BASH_REMATCH[1]}; unit=${BASH_REMATCH[2]}; val=${BASH_REMATCH[3]}
    case "${kind}" in
      weight) case "${WEIGHT_UNITS}" in *" ${unit} "*) ;; *) echo "FAIL: чужой юнит ${unit} в ${file}"; return 1 ;; esac
              valid_weight "${val}" || { echo "FAIL: плохой вес '${val}' у ${unit}"; return 1; } ;;
      low)    case "${LOW_UNITS}" in *" ${unit} "*) ;; *) echo "FAIL: чужой юнит ${unit} в ${file}"; return 1 ;; esac
              valid_low "${val}" || { echo "FAIL: плохой MemoryLow '${val}' у ${unit}"; return 1; } ;;
    esac
  done < "${file}"
  [ "${marks}" = 1 ] || { echo "FAIL: в ${file} маркер 'complete' не один раз (${marks}) — разберите вручную, ничего не менял"; return 1; }
  return 0
}

echo "== вес процессора (сейчас -> станет):"
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  if loaded "${unit}"; then echo "   ${unit}: $(weight_now "${unit}" || echo '?') -> CPUWeight=${val}"; else echo "   ${unit}: юнита нет — пропуск"; fi; done
echo "== защита памяти (сейчас -> станет):"
for l in "${LOWS[@]}"; do IFS=: read -r unit val <<< "${l}"
  if loaded "${unit}"; then echo "   ${unit}: $(low_now "${unit}" || echo '?') -> MemoryLow=${val}"; else echo "   ${unit}: юнита нет — пропуск"; fi; done
echo "== таймер возврата: ${RESTORE_AT_CAL}"
[ "${mode}" = apply ] || { echo "== сухой прогон. Применить: sudo hw-root-apply site-priority --apply"; exit 0; }

mkdir -p "${HW_STATE_DIR}" "${HW_LIBEXEC}"
# 0) Общий замок с откатом (таймер запускает его мимо hw-root-apply): откат не пройдёт посреди apply.
exec 9>"${HW_STATE_DIR}/lock"
flock -w "${HW_LOCK_WAIT}" 9 || die "замок ${HW_STATE_DIR}/lock занят (идёт откат?) — ничего не менял"
now="${HW_NOW:-$(date -u +%s)}"
[ "${now}" -lt "${RESTORE_AT_EPOCH}" ] || die "срок приоритета (${RESTORE_AT_CAL}) прошёл, пока ждал замок — ничего не меняю"
# 0.5) Снимок уже есть — полная проверка ДО любых изменений (правило то же, что в откате):
# испорченный снимок не должен ни ставить свойства, ни переписывать таймер и закреплённую копию.
if [ -f "${STATE}" ]; then
  validate_state "${STATE}" || die "состояние ${STATE} испорчено — ничего не менял, таймер и значения не тронуты"
fi
# 1) СНАЧАЛА таймер возврата: если дальше что-то упадёт, откат всё равно случится в срок.
#    Закреплённая копия отката не зависит от будущего состояния репозитория.
src="$(dirname "$(readlink -f "$0")")/site-priority-rollback.sh"
[ -f "${src}" ] || die "нет ${src} рядом со скриптом — ничего не менял"
install -m 0700 "${src}" "${HW_LIBEXEC}/rollback.sh"
printf '[Unit]\nDescription=HW_CLAUDE_SITE_PRIORITY_v1 restore (01.12 00:00 МСК)\nStartLimitIntervalSec=0\n[Service]\nType=oneshot\nExecStart=/bin/bash %s/rollback.sh --apply\nRestart=on-failure\nRestartSec=300\n' "${HW_LIBEXEC}" > "${HW_UNIT_DIR}/${TIMER}.service"
printf '[Unit]\nDescription=HW_CLAUDE_SITE_PRIORITY_v1 restore timer\n[Timer]\nOnCalendar=%s\nAccuracySec=1s\nPersistent=true\n[Install]\nWantedBy=timers.target\n' "${RESTORE_AT_CAL}" > "${HW_UNIT_DIR}/${TIMER}.timer"
"${HW_SYSTEMCTL}" daemon-reload && "${HW_SYSTEMCTL}" enable --now "${TIMER}.timer" || die "таймер возврата не включился — ничего не менял"
"${HW_SYSTEMCTL}" is-active -q "${TIMER}.timer" || die "таймер ${TIMER}.timer не активен — ничего не менял"

# 2) Прежние значения CPUWeight и MemoryLow — один раз и атомарно: временный файл целиком, затем mv.
if [ ! -f "${STATE}" ]; then
  tmp="$(mktemp "${HW_STATE_DIR}/.state.XXXXXX")"
  for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
    ls_="$(loadstate "${unit}")" || { rm -f "${tmp}"; die "не прочитал LoadState ${unit} — ничего не менял"; }
    [ "${ls_}" = loaded ] || continue
    cur="$(weight_now "${unit}")" || { rm -f "${tmp}"; die "не прочитал CPUWeight ${unit} — ничего не менял"; }
    echo "weight ${unit} ${cur}" >> "${tmp}"
  done
  for l in "${LOWS[@]}"; do IFS=: read -r unit val <<< "${l}"
    ls_="$(loadstate "${unit}")" || { rm -f "${tmp}"; die "не прочитал LoadState ${unit} — ничего не менял"; }
    [ "${ls_}" = loaded ] || continue
    cur="$(low_now "${unit}")" || { rm -f "${tmp}"; die "не прочитал MemoryLow ${unit} — ничего не менял"; }
    echo "low ${unit} ${cur}" >> "${tmp}"
  done
  echo "complete" >> "${tmp}"
  mv -f "${tmp}" "${STATE}"
fi
# полная проверка снимка — после атомарной записи (та же, что у отката)
validate_state "${STATE}" || die "состояние ${STATE} неполное — разберите вручную, ничего не менял"

bad=0
# 3) Свойства — только юнитам, чьё прежнее значение сохранено (откат вернёт ровно их).
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  grep -q "^weight ${unit} " "${STATE}" || continue
  "${HW_SYSTEMCTL}" set-property --runtime "${unit}" "CPUWeight=${val}" || { echo "FAIL: set-property ${unit} CPUWeight"; bad=1; }
done
for l in "${LOWS[@]}"; do IFS=: read -r unit val <<< "${l}"
  grep -q "^low ${unit} " "${STATE}" || continue
  "${HW_SYSTEMCTL}" set-property --runtime "${unit}" "MemoryLow=${val}" || { echo "FAIL: set-property ${unit} MemoryLow"; bad=1; }
done

# 4) Обратное чтение (MemoryLow у systemd отдаётся в байтах — сравниваем в байтах).
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  grep -q "^weight ${unit} " "${STATE}" || continue
  got="$(weight_now "${unit}" || echo '?')"; [ "${got}" = "${val}" ] || { echo "FAIL: ${unit} CPUWeight=${got}, ждали ${val}"; bad=1; }
done
for l in "${LOWS[@]}"; do IFS=: read -r unit val <<< "${l}"
  grep -q "^low ${unit} " "${STATE}" || continue
  got="$(low_now "${unit}" || echo '?')"; want="$(to_bytes "${val}")" || want='?'
  [ "${got}" = "${want}" ] || { echo "FAIL: ${unit} MemoryLow=${got}, ждали ${val}"; bad=1; }
done
echo "== состояние для отката: ${STATE}"; sed 's/^/   /' "${STATE}"
if [ "${bad}" = 0 ]; then echo "OK: CPUWeight и MemoryLow стоят, возврат ${RESTORE_AT_CAL}"; fi
exit "${bad}"
