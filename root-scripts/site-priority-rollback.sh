#!/usr/bin/env bash
# site-priority-rollback — откат site-priority (HW_CLAUDE_SITE_PRIORITY_v1): возвращает ровно сохранённые
# CPUWeight и MemoryLow (тоже --runtime), снимает таймер возврата hw-site-priority-restore и его юниты.
# Запускается вручную или таймером (2026-11-30 21:00:30 UTC = 01.12 00:00:30 МСК) из закреплённой копии;
# при сбое служба таймера повторяет откат каждые 5 минут (Restart=on-failure), пока он не пройдёт.
# Ошибка одного шага не обрывает остальные: все значения пробуются, итог — по обратному чтению.
# Состояния нет — ничего не меняет, код 0. Целостность снимка проверяется до первого изменения (и в
# сухом прогоне): ровно одна строка-маркер 'complete' последней, каждая прочая строка ровно вида
# "weight|low <юнит> <значение>" с известным юнитом и значением по регулярке. Иное — FAIL, код 1,
# ничего не менять, состояние и таймер не удалять. Правило то же, что в site-priority.sh.
# Без --apply: сухой прогон. С --apply: применить и прочитать обратно. Повтор безопасен.
# Откат отката: sudo hw-root-apply site-priority --apply (до срока)
set -uo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SYSTEMCTL="systemctl"
HW_STATE_DIR="/var/lib/hw-root-apply/site-priority"
HW_UNIT_DIR="/etc/systemd/system"
HW_LOCK_WAIT=900
# END HW PATHS

STATE="${HW_STATE_DIR}/state"
TIMER=hw-site-priority-restore
case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'site-priority-rollback: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
if [ "${mode}" = apply ] && [ -d "${HW_STATE_DIR}" ]; then
  # общий замок с site-priority: не вклиниваться посреди apply
  exec 9>"${HW_STATE_DIR}/lock"
  flock -w "${HW_LOCK_WAIT}" 9 || { echo "FAIL: замок ${HW_STATE_DIR}/lock занят — повторю позже"; exit 1; }
fi
if [ ! -f "${STATE}" ]; then
  echo "== состояния ${STATE} нет: site-priority не применялся или откат уже сделан"
  if [ "${mode}" = apply ]; then
    "${HW_SYSTEMCTL}" disable --now "${TIMER}.timer" >/dev/null 2>&1 || true
    rm -f "${HW_UNIT_DIR}/${TIMER}.timer" "${HW_UNIT_DIR}/${TIMER}.service"
    "${HW_SYSTEMCTL}" daemon-reload >/dev/null 2>&1 || true
  fi
  exit 0
fi
echo "== снимок для отката: ${STATE}"
target() { [ "$1" = unset ] && echo 100 || echo "$1"; }   # unset = вес по умолчанию 100, idle = вернуть idle
valid_weight() { [[ "$1" =~ ^([0-9]+|unset|idle)$ ]]; }
valid_low() { [[ "$1" =~ ^([0-9]+|infinity)$ ]]; }
# известные юниты снимка (тот же список в site-priority.sh)
WEIGHT_UNITS=" user.slice "
LOW_UNITS=" user.slice user-997.slice user@997.service "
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
# Целостность снимка — до первого изменения: испорченный снимок не должен ни менять свойства,
# ни снимать таймер (иначе откат объявит успех и оставит приоритет).
validate_state "${STATE}" || { echo "FAIL: состояние ${STATE} испорчено — ничего не менял, состояние и таймер не тронуты"; exit 1; }
echo "== будет возвращено:"; sed 's/^/   /' "${STATE}"
[ "${mode}" = apply ] || { echo "== сухой прогон. Применить: sudo hw-root-apply site-priority-rollback --apply"; exit 0; }

bad=0
# состояние проверено выше целиком: внутри дальше ему доверяем
while read -r kind a b; do
  case "${kind}" in
    weight) "${HW_SYSTEMCTL}" set-property --runtime "${a}" "CPUWeight=$(target "${b}")" || { echo "FAIL: set-property ${a}"; bad=1; } ;;
    low)    "${HW_SYSTEMCTL}" set-property --runtime "${a}" "MemoryLow=${b}" || { echo "FAIL: set-property ${a}"; bad=1; } ;;
  esac
done < <(grep -vx complete "${STATE}")
# обратное чтение
while read -r kind a b; do
  case "${kind}" in
    weight) got="$("${HW_SYSTEMCTL}" show -p CPUWeight --value "${a}" 2>/dev/null || echo '?')"
            [ "${got}" = "$(target "${b}")" ] || { echo "FAIL: ${a} CPUWeight=${got}, ждали $(target "${b}")"; bad=1; } ;;
    low)    got="$("${HW_SYSTEMCTL}" show -p MemoryLow --value "${a}" 2>/dev/null || echo '?')"
            [ "${got}" = "${b}" ] || { echo "FAIL: ${a} MemoryLow=${got}, ждали ${b}"; bad=1; } ;;
  esac
done < <(grep -vx complete "${STATE}")
if [ "${bad}" = 0 ]; then
  mv "${STATE}" "${STATE}.done.$(date -u +%Y%m%dT%H%M%SZ)"
  "${HW_SYSTEMCTL}" disable --now "${TIMER}.timer" >/dev/null 2>&1 || true
  rm -f "${HW_UNIT_DIR}/${TIMER}.timer" "${HW_UNIT_DIR}/${TIMER}.service"
  "${HW_SYSTEMCTL}" daemon-reload || true
  echo "OK: CPUWeight и MemoryLow возвращены, таймер снят"
fi
exit "${bad}"
