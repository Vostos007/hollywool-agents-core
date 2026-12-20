#!/usr/bin/env bash
# ci-priority — HW work: приоритет процессора и ввода-вывода раннерам CI над агентами (HW_CLAUDE_CI_PRIORITY_v1).
# Решение владельца 17.11 (~22:00 UTC): «главное чтобы CI шли в приоритете» и «сайт hollywool.ru не обижать».
# Сегодняшний site-priority (user.slice CPUWeight=1000, MemoryLow=8G у user.slice, user-997.slice,
# user@997.service) остаётся нетронутым; user.slice, user-997.slice, user@997.service, orca-worker.service
# и docker этот скрипт не трогает никогда.
# Что делает:
#   1) вес процессора (--runtime, до перезагрузки): CPUWeight=800 у system-hwci.slice,
#      github-runner-4.service, github-runner-hollywool-ru.service (оба вне system-hwci.slice);
#   2) вес ввода-вывода (--runtime): IOWeight=800 у тех же трёх юнитов;
#   3) таймер возврата на 2026-11-18 12:00:00 UTC (18.11 15:00 МСК): закреплённая копия отката.
# Без --apply: сухой прогон (какие свойства поставит). С --apply: применить и прочитать обратно.
# Повторный --apply безопасен: прежние значения пишутся в состояние только при первом запуске, а
# существующий снимок проверяется целиком ДО изменений (то же правило, что в откате).
# Откат: sudo hw-root-apply ci-priority-rollback --apply   (то же делает таймер в срок)
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_STATE_DIR="/var/lib/hw-root-apply/ci-priority"
HW_UNIT_DIR="/etc/systemd/system"
HW_LIBEXEC="/usr/local/libexec/hw-ci-priority"
HW_NOW=""
HW_LOCK_WAIT=900
# END HW PATHS

RESTORE_AT_EPOCH=1795003200            # 2026-11-18T12:00:00Z
RESTORE_AT_CAL="2026-11-18 12:00:00 UTC"
# юнит:вес процессора
WEIGHTS=("system-hwci.slice:800" "github-runner-4.service:800" "github-runner-hollywool-ru.service:800")
# юнит:вес ввода-вывода
IOS=("system-hwci.slice:800" "github-runner-4.service:800" "github-runner-hollywool-ru.service:800")
STATE="${HW_STATE_DIR}/state"
TIMER=hw-ci-priority-restore

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'ci-priority: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
die() { printf 'FAIL: %s\n' "$*"; exit 1; }
now="${HW_NOW:-$(date -u +%s)}"
[ "${now}" -lt "${RESTORE_AT_EPOCH}" ] || die "срок приоритета (${RESTORE_AT_CAL}) уже прошёл — ничего не меняю"

# вес процессора из systemd (учитывает drop-in и неактивные юниты); настоящий systemd 257 печатает число, idle или [not set]:
# число -> то же число, idle -> idle, прочее -> unset (= 100 по умолчанию).
# Сбой самого чтения — код 1: вызывающий решает, прерываться ли (подменять вес нельзя).
weight_now() { local v; v="$("${HW_SYSTEMCTL}" show -p CPUWeight --value "$1" 2>/dev/null)" || return 1; [[ "${v}" =~ ^[0-9]+$ || "${v}" = idle ]] && echo "${v}" || echo unset; }
# IOWeight из systemd: число (1..10000) или [not set]; число -> то же число, прочее -> unset (= 100 по умолчанию).
io_now() { local v; v="$("${HW_SYSTEMCTL}" show -p IOWeight --value "$1" 2>/dev/null)" || return 1; [[ "${v}" =~ ^[0-9]+$ ]] && echo "${v}" || echo unset; }
loadstate() { "${HW_SYSTEMCTL}" show -p LoadState --value "$1" 2>/dev/null; }
loaded() { [ "$(loadstate "$1" || true)" = loaded ]; }

# известные юниты снимка (тот же список в ci-priority-rollback.sh)
WEIGHT_UNITS=" system-hwci.slice github-runner-4.service github-runner-hollywool-ru.service "
IO_UNITS=" system-hwci.slice github-runner-4.service github-runner-hollywool-ru.service "
valid_weight() { [[ "$1" =~ ^([0-9]+|unset|idle)$ ]]; }
valid_io() { [[ "$1" =~ ^([0-9]+|unset)$ ]]; }
# Целостность снимка (правило одинаково в ci-priority.sh и ci-priority-rollback.sh):
# ровно одна строка-маркер 'complete', и она последняя; каждая прочая строка ровно вида
# "weight|io <юнит> <значение>" (разделитель — ровно один пробел) с известным юнитом и значением по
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
    [[ "${line}" =~ ^(weight|io)\ ([^[:space:]]+)\ ([^[:space:]]+)$ ]] || {
      echo "FAIL: неизвестная строка '${line}' в ${file} — разберите вручную, ничего не менял"; return 1; }
    kind=${BASH_REMATCH[1]}; unit=${BASH_REMATCH[2]}; val=${BASH_REMATCH[3]}
    case "${kind}" in
      weight) case "${WEIGHT_UNITS}" in *" ${unit} "*) ;; *) echo "FAIL: чужой юнит ${unit} в ${file}"; return 1 ;; esac
              valid_weight "${val}" || { echo "FAIL: плохой вес '${val}' у ${unit}"; return 1; } ;;
      io)     case "${IO_UNITS}" in *" ${unit} "*) ;; *) echo "FAIL: чужой юнит ${unit} в ${file}"; return 1 ;; esac
              valid_io "${val}" || { echo "FAIL: плохой IOWeight '${val}' у ${unit}"; return 1; } ;;
    esac
  done < "${file}"
  [ "${marks}" = 1 ] || { echo "FAIL: в ${file} маркер 'complete' не один раз (${marks}) — разберите вручную, ничего не менял"; return 1; }
  return 0
}

echo "== вес процессора (сейчас -> станет):"
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  if loaded "${unit}"; then echo "   ${unit}: $(weight_now "${unit}" || echo '?') -> CPUWeight=${val}"; else echo "   ${unit}: юнита нет — пропуск"; fi; done
echo "== вес ввода-вывода (сейчас -> станет):"
for i in "${IOS[@]}"; do IFS=: read -r unit val <<< "${i}"
  if loaded "${unit}"; then echo "   ${unit}: $(io_now "${unit}" || echo '?') -> IOWeight=${val}"; else echo "   ${unit}: юнита нет — пропуск"; fi; done
echo "== таймер возврата: ${RESTORE_AT_CAL}"
[ "${mode}" = apply ] || { echo "== сухой прогон. Применить: sudo hw-root-apply ci-priority --apply"; exit 0; }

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
src="$(dirname "$(readlink -f "$0")")/ci-priority-rollback.sh"
[ -f "${src}" ] || die "нет ${src} рядом со скриптом — ничего не менял"
install -m 0700 "${src}" "${HW_LIBEXEC}/rollback.sh"
printf '[Unit]\nDescription=HW_CLAUDE_CI_PRIORITY_v1 restore (18.11 12:00 UTC)\nStartLimitIntervalSec=0\n[Service]\nType=oneshot\nExecStart=/bin/bash %s/rollback.sh --apply\nRestart=on-failure\nRestartSec=300\n' "${HW_LIBEXEC}" > "${HW_UNIT_DIR}/${TIMER}.service"
printf '[Unit]\nDescription=HW_CLAUDE_CI_PRIORITY_v1 restore timer\n[Timer]\nOnCalendar=%s\nAccuracySec=1s\nPersistent=true\n[Install]\nWantedBy=timers.target\n' "${RESTORE_AT_CAL}" > "${HW_UNIT_DIR}/${TIMER}.timer"
if ! "${HW_SYSTEMCTL}" daemon-reload || ! "${HW_SYSTEMCTL}" enable --now "${TIMER}.timer"; then
  die "таймер возврата не включился — ничего не менял"
fi
"${HW_SYSTEMCTL}" is-active -q "${TIMER}.timer" || die "таймер ${TIMER}.timer не активен — ничего не менял"

# 2) Прежние значения CPUWeight и IOWeight — один раз и атомарно: временный файл целиком, затем mv.
if [ ! -f "${STATE}" ]; then
  tmp="$(mktemp "${HW_STATE_DIR}/.state.XXXXXX")"
  for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
    ls_="$(loadstate "${unit}")" || { rm -f "${tmp}"; die "не прочитал LoadState ${unit} — ничего не менял"; }
    [ "${ls_}" = loaded ] || continue
    cur="$(weight_now "${unit}")" || { rm -f "${tmp}"; die "не прочитал CPUWeight ${unit} — ничего не менял"; }
    echo "weight ${unit} ${cur}" >> "${tmp}"
  done
  for i in "${IOS[@]}"; do IFS=: read -r unit val <<< "${i}"
    ls_="$(loadstate "${unit}")" || { rm -f "${tmp}"; die "не прочитал LoadState ${unit} — ничего не менял"; }
    [ "${ls_}" = loaded ] || continue
    cur="$(io_now "${unit}")" || { rm -f "${tmp}"; die "не прочитал IOWeight ${unit} — ничего не менял"; }
    echo "io ${unit} ${cur}" >> "${tmp}"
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
for i in "${IOS[@]}"; do IFS=: read -r unit val <<< "${i}"
  grep -q "^io ${unit} " "${STATE}" || continue
  "${HW_SYSTEMCTL}" set-property --runtime "${unit}" "IOWeight=${val}" || { echo "FAIL: set-property ${unit} IOWeight"; bad=1; }
done

# 4) Обратное чтение.
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  grep -q "^weight ${unit} " "${STATE}" || continue
  got="$(weight_now "${unit}" || echo '?')"; [ "${got}" = "${val}" ] || { echo "FAIL: ${unit} CPUWeight=${got}, ждали ${val}"; bad=1; }
done
for i in "${IOS[@]}"; do IFS=: read -r unit val <<< "${i}"
  grep -q "^io ${unit} " "${STATE}" || continue
  got="$(io_now "${unit}" || echo '?')"; [ "${got}" = "${val}" ] || { echo "FAIL: ${unit} IOWeight=${got}, ждали ${val}"; bad=1; }
done
echo "== состояние для отката: ${STATE}"; sed 's/^/   /' "${STATE}"
if [ "${bad}" = 0 ]; then echo "OK: CPUWeight и IOWeight стоят, возврат ${RESTORE_AT_CAL}"; fi
exit "${bad}"
