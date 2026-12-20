#!/usr/bin/env bash
# sale-priority — HW work: процессор сайту hollywool.ru на распродажу 12–15.11.2026 (HW_CLAUDE_SALE_PRIORITY_v1).
# Решение владельца 12.11: «выделить ресурсы сервера до 15 ноября включительно, чтобы никакие работы и тесты не забирали».
# Сайт — rootless docker пользователя orca (user.slice/…/user@997.service); его веса внутри ставит
# ~/.local/share/hw-sale-priority/user-priority.sh. Этот скрипт — системная часть:
#   1) останавливает системные раннеры CI (actions.runner.*.service, github-runner*.service); задание на занятом
#      раннере прерывается — по решению владельца тесты до 16.11 не идут, отменённое повторить после;
#   2) веса процессора на время (--runtime, до перезагрузки): user.slice 1000, orca-worker.service 20 (агенты),
#      ollama.service 20, system-hwci.slice 10. Агенты не останавливаются, только уступают сайту;
#   3) ставит таймер возврата на 2026-11-15 21:00:30 UTC (16.11 00:00 МСК): закреплённая копия отката.
# Без --apply: сухой прогон (что остановит и какие веса поставит). С --apply: применить и прочитать обратно.
# Повторный --apply безопасен: прежние веса пишутся в состояние только при первом запуске.
# Откат: sudo hw-root-apply sale-priority-rollback --apply   (то же делает таймер в срок)
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_CG="/sys/fs/cgroup"
HW_STATE_DIR="/var/lib/hw-root-apply/sale-priority"
HW_UNIT_DIR="/etc/systemd/system"
HW_LIBEXEC="/usr/local/libexec/hw-sale-priority"
HW_NOW=""
HW_LOCK_WAIT=900
# END HW PATHS

RESTORE_AT_EPOCH=1794776430            # 2026-11-15T21:00:30Z
RESTORE_AT_CAL="2026-11-15 21:00:30 UTC"
RUNNER_RE='^(actions\.runner\..+|github-runner[A-Za-z0-9_.@-]*)\.service$'
# юнит:вес
WEIGHTS=("user.slice:1000" "orca-worker.service:20" "ollama.service:20" "system-hwci.slice:10")
STATE="${HW_STATE_DIR}/state"
TIMER=hw-sale-priority-restore

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'sale-priority: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
die() { printf 'FAIL: %s\n' "$*"; exit 1; }
now="${HW_NOW:-$(date -u +%s)}"
[ "${now}" -lt "${RESTORE_AT_EPOCH}" ] || die "срок приоритета (${RESTORE_AT_CAL}) уже прошёл — ничего не меняю"

runners() { "${HW_SYSTEMCTL}" list-units --type=service --state=active --plain --no-legend 2>/dev/null | awk '{print $1}' | grep -E "${RUNNER_RE}" || true; }
busy() {  # 1 = на раннере идёт задание (есть Runner.Worker в cgroup юнита)
  local d f p
  d="$(find "${HW_CG}/system.slice" -maxdepth 3 -type d -name "$1" 2>/dev/null | head -1)"
  [ -n "${d}" ] || return 1
  while IFS= read -r f; do while IFS= read -r p; do
    tr '\0' ' ' < "/proc/${p}/cmdline" 2>/dev/null | grep -q 'Runner.Worker' && return 0
  done < "${f}"; done < <(find "${d}" -name cgroup.procs 2>/dev/null)
  return 1
}
# вес из systemd (учитывает drop-in и неактивные юниты); не число -> unset (= 100 по умолчанию).
# Сбой самого чтения — код 1: вызывающий решает, прерываться ли (подменять вес нельзя).
weight_now() { local v; v="$("${HW_SYSTEMCTL}" show -p CPUWeight --value "$1" 2>/dev/null)" || return 1; [[ "${v}" =~ ^[0-9]+$ ]] && echo "${v}" || echo unset; }
loadstate() { "${HW_SYSTEMCTL}" show -p LoadState --value "$1" 2>/dev/null; }
loaded() { [ "$(loadstate "$1" || true)" = loaded ]; }

list="$(runners)"
echo "== раннеры CI, будут остановлены:"
if [ -n "${list}" ]; then while IFS= read -r u; do
  if busy "${u}"; then echo "   ${u} (ЗАНЯТ: задание прервётся)"; else echo "   ${u}"; fi
done <<< "${list}"; else echo "   (активных нет)"; fi
echo "== веса процессора (сейчас -> станет):"
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  if loaded "${unit}"; then echo "   ${unit}: $(weight_now "${unit}" || echo '?') -> ${val}"; else echo "   ${unit}: юнита нет — пропуск"; fi; done
echo "== таймер возврата: ${RESTORE_AT_CAL}"
[ "${mode}" = apply ] || { echo "== сухой прогон. Применить: sudo hw-root-apply sale-priority --apply"; exit 0; }

mkdir -p "${HW_STATE_DIR}" "${HW_LIBEXEC}"
# 0) Общий замок с откатом (таймер запускает его мимо hw-root-apply): откат не пройдёт посреди apply.
exec 9>"${HW_STATE_DIR}/lock"
flock -w "${HW_LOCK_WAIT}" 9 || die "замок ${HW_STATE_DIR}/lock занят (идёт откат?) — ничего не менял"
now="${HW_NOW:-$(date -u +%s)}"
[ "${now}" -lt "${RESTORE_AT_EPOCH}" ] || die "срок приоритета (${RESTORE_AT_CAL}) прошёл, пока ждал замок — ничего не меняю"
# 1) СНАЧАЛА таймер возврата: если дальше что-то упадёт, откат всё равно случится в срок.
#    Закреплённая копия отката не зависит от будущего состояния репозитория.
src="$(dirname "$(readlink -f "$0")")/sale-priority-rollback.sh"
[ -f "${src}" ] || die "нет ${src} рядом со скриптом — ничего не менял"
install -m 0700 "${src}" "${HW_LIBEXEC}/rollback.sh"
printf '[Unit]\nDescription=HW_CLAUDE_SALE_PRIORITY_v1 restore (16.11 00:00 МСК)\nStartLimitIntervalSec=0\n[Service]\nType=oneshot\nExecStart=/bin/bash %s/rollback.sh --apply\nRestart=on-failure\nRestartSec=300\n' "${HW_LIBEXEC}" > "${HW_UNIT_DIR}/${TIMER}.service"
printf '[Unit]\nDescription=HW_CLAUDE_SALE_PRIORITY_v1 restore timer\n[Timer]\nOnCalendar=%s\nAccuracySec=1s\nPersistent=true\n[Install]\nWantedBy=timers.target\n' "${RESTORE_AT_CAL}" > "${HW_UNIT_DIR}/${TIMER}.timer"
"${HW_SYSTEMCTL}" daemon-reload && "${HW_SYSTEMCTL}" enable --now "${TIMER}.timer" || die "таймер возврата не включился — ничего не менял"
"${HW_SYSTEMCTL}" is-active -q "${TIMER}.timer" || die "таймер ${TIMER}.timer не активен — ничего не менял"

# 2) Прежние веса — один раз и атомарно: временный файл целиком, затем mv.
if [ ! -f "${STATE}" ]; then
  tmp="$(mktemp "${HW_STATE_DIR}/.state.XXXXXX")"
  for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
    ls_="$(loadstate "${unit}")" || { rm -f "${tmp}"; die "не прочитал LoadState ${unit} — веса не менял"; }
    [ "${ls_}" = loaded ] || continue
    cur="$(weight_now "${unit}")" || { rm -f "${tmp}"; die "не прочитал CPUWeight ${unit} — веса не менял"; }
    echo "weight ${unit} ${cur}" >> "${tmp}"
  done
  echo "weights-complete" >> "${tmp}"
  mv -f "${tmp}" "${STATE}"
fi
grep -qx 'weights-complete' "${STATE}" || die "состояние ${STATE} неполное — разберите вручную, ничего не менял"

bad=0
# 3) Раннеры: сначала записать, потом остановить (откат запустит ровно их).
if [ -n "${list}" ]; then while IFS= read -r u; do
  grep -qxF "unit ${u}" "${STATE}" || echo "unit ${u}" >> "${STATE}"
  "${HW_SYSTEMCTL}" stop "${u}" || { echo "FAIL: stop ${u}"; bad=1; }
done <<< "${list}"; fi
# 4) Веса — только тем юнитам, чей прежний вес сохранён (откат вернёт ровно их).
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  grep -q "^weight ${unit} " "${STATE}" || continue
  "${HW_SYSTEMCTL}" set-property --runtime "${unit}" "CPUWeight=${val}" || { echo "FAIL: set-property ${unit}"; bad=1; }
done

# 5) Обратное чтение.
left="$(runners)"; [ -z "${left}" ] || { echo "FAIL: раннеры ещё активны: ${left//$'\n'/ }"; bad=1; }
for w in "${WEIGHTS[@]}"; do IFS=: read -r unit val <<< "${w}"
  grep -q "^weight ${unit} " "${STATE}" || continue
  got="$(weight_now "${unit}" || echo '?')"; [ "${got}" = "${val}" ] || { echo "FAIL: ${unit} weight=${got}, ждали ${val}"; bad=1; }
done
echo "== состояние для отката: ${STATE}"; sed 's/^/   /' "${STATE}"
[ "${bad}" = 0 ] && echo "OK: раннеры остановлены, веса стоят, возврат ${RESTORE_AT_CAL}"
exit "${bad}"
