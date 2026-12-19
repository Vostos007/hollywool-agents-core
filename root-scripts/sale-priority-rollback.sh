#!/usr/bin/env bash
# sale-priority-rollback — откат sale-priority (HW_CLAUDE_SALE_PRIORITY_v1): прежние веса процессора,
# запуск ровно тех раннеров CI, что остановил sale-priority, снятие таймера возврата.
# Запускается вручную или таймером hw-sale-priority-restore.timer (2026-11-15 21:00:30 UTC) из закреплённой копии;
# при сбое служба таймера повторяет откат каждые 5 минут (Restart=on-failure), пока он не пройдёт.
# Ошибка одного шага не обрывает остальные: все веса и раннеры пробуются, итог — по обратному чтению.
# Без --apply: сухой прогон. С --apply: применить и прочитать обратно. Повтор безопасен.
# Откат отката: sudo hw-root-apply sale-priority --apply (до срока)
set -uo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_STATE_DIR="/var/lib/hw-root-apply/sale-priority"
HW_UNIT_DIR="/etc/systemd/system"
HW_LOCK_WAIT=900
# END HW PATHS

STATE="${HW_STATE_DIR}/state"
TIMER=hw-sale-priority-restore
RUNNER_RE='^(actions\.runner\..+|github-runner[A-Za-z0-9_.@-]*)\.service$'
WEIGHT_UNITS=" user.slice orca-worker.service ollama.service system-hwci.slice "
case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'sale-priority-rollback: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
if [ "${mode}" = apply ] && [ -d "${HW_STATE_DIR}" ]; then
  # общий замок с sale-priority: не вклиниваться посреди apply
  exec 9>"${HW_STATE_DIR}/lock"
  flock -w "${HW_LOCK_WAIT}" 9 || { echo "FAIL: замок ${HW_STATE_DIR}/lock занят — повторю позже"; exit 1; }
fi
if [ ! -f "${STATE}" ]; then
  echo "== состояния ${STATE} нет: sale-priority не применялся или откат уже сделан"
  if [ "${mode}" = apply ]; then
    "${HW_SYSTEMCTL}" disable --now "${TIMER}.timer" >/dev/null 2>&1 || true
    rm -f "${HW_UNIT_DIR}/${TIMER}.timer" "${HW_UNIT_DIR}/${TIMER}.service"
    "${HW_SYSTEMCTL}" daemon-reload >/dev/null 2>&1 || true
  fi
  exit 0
fi
echo "== будет возвращено:"; sed 's/^/   /' "${STATE}"
[ "${mode}" = apply ] || { echo "== сухой прогон. Применить: sudo hw-root-apply sale-priority-rollback --apply"; exit 0; }

target() { [ "$1" = unset ] && echo 100 || echo "$1"; }   # unset = вес по умолчанию 100
valid_weight() { [[ "$1" =~ ^([0-9]+|unset)$ ]]; }
bad=0
while read -r kind a b; do
  case "${kind}" in
    weight) case "${WEIGHT_UNITS}" in *" ${a} "*) ;; *) echo "WARN: чужой юнит ${a} — пропуск"; continue ;; esac
            valid_weight "${b}" || { echo "FAIL: плохой вес '${b}' у ${a}"; bad=1; continue; }
            "${HW_SYSTEMCTL}" set-property --runtime "${a}" "CPUWeight=$(target "${b}")" || { echo "FAIL: set-property ${a}"; bad=1; } ;;
    unit)   [[ "${a}" =~ ${RUNNER_RE} ]] || { echo "WARN: не раннер ${a} — пропуск"; continue; }
            "${HW_SYSTEMCTL}" start "${a}" || { echo "FAIL: start ${a}"; bad=1; } ;;
  esac
done < "${STATE}"
# обратное чтение
while read -r kind a b; do
  case "${kind}" in
    weight) case "${WEIGHT_UNITS}" in *" ${a} "*) ;; *) continue ;; esac
            valid_weight "${b}" || continue
            got="$("${HW_SYSTEMCTL}" show -p CPUWeight --value "${a}" 2>/dev/null || echo '?')"
            [ "${got}" = "$(target "${b}")" ] || { echo "FAIL: ${a} weight=${got}, ждали $(target "${b}")"; bad=1; } ;;
    unit)   [[ "${a}" =~ ${RUNNER_RE} ]] || continue
            "${HW_SYSTEMCTL}" is-active -q "${a}" || { echo "FAIL: ${a} не активен"; bad=1; } ;;
  esac
done < "${STATE}"
if [ "${bad}" = 0 ]; then
  mv "${STATE}" "${STATE}.done.$(date -u +%Y%m%dT%H%M%SZ)"
  "${HW_SYSTEMCTL}" disable "${TIMER}.timer" >/dev/null 2>&1 || true
  rm -f "${HW_UNIT_DIR}/${TIMER}.timer" "${HW_UNIT_DIR}/${TIMER}.service"
  "${HW_SYSTEMCTL}" daemon-reload || true
  echo "OK: веса возвращены, раннеры запущены, таймер снят"
fi
exit "${bad}"
