#!/usr/bin/env bash
# hw-root-apply-self-update — обновляет установленную программу hw-root-apply
# из этого же root-клона. Установленная программа — копия в системном каталоге,
# правка в репозитории сама на сервер не попадает; этот скрипт ставит новую
# версию без владельца.
# Без --apply: показывает sha256 установленной и новой версии, ничего не меняет.
# С --apply: новая версия проходит bash -n, старая копируется в бэкап,
# ставится новая, sha256 установленной сверяется с новой.
# Откат: install -m 0755 "$HW_BACKUP" "$HW_INSTALLED"
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SBIN_DIR="/usr/local/sbin"
HW_BACKUP_DIR="/var/lib/hw-root-apply"
# END HW PATHS
HW_INSTALLED="${HW_SBIN_DIR}/hw-root-apply"
HW_BACKUP="${HW_BACKUP_DIR}/hw-root-apply.prev"
HW_SRC="$(cd "$(dirname "$0")/.." && pwd)/ops/hw-root-apply/hw-root-apply"

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *)
    printf 'hw-root-apply-self-update: неизвестный аргумент: %s\n' "${1}" >&2
    exit 2
    ;;
esac

sha_of() {
  local f="$1" h=""
  h="$(sha256sum -- "${f}" 2>/dev/null | awk '{print $1}')" || true
  printf '%s' "${h}"
}

new_sha="$(sha_of "${HW_SRC}")"
if [ -z "${new_sha}" ]; then
  printf 'hw-root-apply-self-update: нет новой версии: %s\n' "${HW_SRC}" >&2
  exit 4
fi
installed_sha="$(sha_of "${HW_INSTALLED}")"

if [ "${mode}" = "dry" ]; then
  echo "== hw-root-apply-self-update: сухой прогон, ничего не меняется"
  printf 'установленная: %s\n' "${installed_sha:-нет файла}"
  printf 'новая:         %s\n' "${new_sha}"
  printf 'Применить: sudo hw-root-apply hw-root-apply-self-update --apply\n'
fi

if [ "${installed_sha}" = "${new_sha}" ]; then
  echo 'уже актуально'
  exit 0
fi

if [ "${mode}" != "apply" ]; then
  echo '== версии разные. Применить: sudo hw-root-apply hw-root-apply-self-update --apply'
  exit 0
fi

# Новая версия обязана быть синтаксически целой: бракованная не ставится.
if ! bash -n -- "${HW_SRC}"; then
  printf 'hw-root-apply-self-update: ПРОВАЛ: новая версия не проходит bash -n — установленная не тронута\n' >&2
  exit 1
fi

install -d -m 0700 "${HW_BACKUP_DIR}"
if [ -f "${HW_INSTALLED}" ]; then
  install -o root -g root -m 0600 "${HW_INSTALLED}" "${HW_BACKUP}"
  printf 'бэкап старой: %s -> %s\n' "${installed_sha}" "${HW_BACKUP}"
fi

install -o root -g root -m 0755 "${HW_SRC}" "${HW_INSTALLED}"
applied_sha="$(sha_of "${HW_INSTALLED}")"
if [ "${applied_sha}" != "${new_sha}" ]; then
  printf 'hw-root-apply-self-update: ПРОВАЛ: sha256 после установки не совпал с новой версией\n' >&2
  exit 1
fi
printf 'OK: установлено %s -> %s\n' "${new_sha}" "${HW_INSTALLED}"
printf 'Откат: install -m 0755 %s %s\n' "${HW_BACKUP}" "${HW_INSTALLED}"
