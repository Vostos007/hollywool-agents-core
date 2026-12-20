#!/usr/bin/env bash
# install.sh — установка узкого sudo-входа hw-root-apply. Владелец запускает один раз:
#   sudo bash install.sh          — сухой прогон: показывает план, ничего не меняет
#   sudo bash install.sh --apply  — выполняет план
# Идемпотентен: повторный запуск дополняет недостающее (клон после добавления ключа).
# Откат канала: rm /etc/sudoers.d/hw-root-apply /usr/local/sbin/hw-root-apply
#               rm -rf /var/lib/hw-root-apply /var/log/hw-root-apply.d
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_SBIN_DIR="/usr/local/sbin"
HW_SUDOERS_FILE="/etc/sudoers.d/hw-root-apply"
HW_ROOT_DIR="/var/lib/hw-root-apply"
HW_LOG_OUT_DIR="/var/log/hw-root-apply.d"
HW_REPO_URL="git@github.com:Vostos007/hollywool-agents.git"
HW_SUDO_USER="orca"
# END HW PATHS

src_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
program_src="${src_dir}/hw-root-apply"
# -F /dev/null: свой ключ канала, конфиг root (~/.ssh/config) не читается.
git_ssh="ssh -F /dev/null -i ${HW_ROOT_DIR}/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=${HW_ROOT_DIR}/known_hosts -o StrictHostKeyChecking=yes"

plan() {
  cat <<EOF
== hw-root-apply: план установки (сухой прогон, ничего не меняется)
1. программа:      ${program_src} -> ${HW_SBIN_DIR}/hw-root-apply (root 0755)
2. sudoers:        ${HW_SUDOERS_FILE}
   строка:         ${HW_SUDO_USER} ALL=(root) NOPASSWD: ${HW_SBIN_DIR}/hw-root-apply
   проверка visudo -cf ДО установки: плохой файл не ставится
3. каталоги:       ${HW_ROOT_DIR} (0700 root), ${HW_LOG_OUT_DIR} (0700 root)
4. ключ:           ssh-keygen -t ed25519 -N '' -f ${HW_ROOT_DIR}/deploy_key
   печатается только публичная часть (.pub); добавить на GitHub без --allow-write
5. known_hosts:    ssh-keyscan github.com > ${HW_ROOT_DIR}/known_hosts
6. проверка:       stat -c %U:%a у ${HW_SBIN_DIR}, программы и sudoers-файла
                   (владелец root, запись только root), иначе отказ
7. клон:           ${HW_REPO_URL} -> ${HW_ROOT_DIR}/repo (после добавления ключа)
Откат: rm ${HW_SUDOERS_FILE} ${HW_SBIN_DIR}/hw-root-apply; rm -rf ${HW_ROOT_DIR} ${HW_LOG_OUT_DIR}
Применить: sudo bash $0 --apply
EOF
}

check_owner_mode() {
  local path="$1" owner mode
  owner="$(stat -c %U "${path}")"
  mode=$(( 8#$(stat -c %a "${path}") ))
  if [ "${owner}" != "root" ] || [ $(( mode & 0022 )) -ne 0 ]; then
    printf 'install: ПРОВАЛ: %s владелец=%s режим=%04o (нужно: владелец root, запись только root)\n' "${path}" "${owner}" "${mode}" >&2
    return 1
  fi
  printf 'install: ok: %s владелец=%s режим=%04o\n' "${path}" "${owner}" "${mode}"
}

if [ "${1:-}" != "--apply" ]; then
  if [ "${1:-}" != "" ]; then
    printf 'install: неизвестный аргумент: %s\n' "${1}" >&2
    exit 2
  fi
  plan
  exit 0
fi

if [ "${EUID}" -ne 0 ]; then
  printf 'install: --apply только от root (sudo bash install.sh --apply)\n' >&2
  exit 1
fi
if [ ! -f "${program_src}" ]; then
  printf 'install: нет файла программы: %s\n' "${program_src}" >&2
  exit 4
fi

# 2. sudoers: проверка visudo ДО установки — плохой файл не ставится.
sudoers_tmp="$(mktemp)"
trap 'rm -f "${sudoers_tmp}"' EXIT
printf '%s ALL=(root) NOPASSWD: %s/hw-root-apply\n' "${HW_SUDO_USER}" "${HW_SBIN_DIR}" > "${sudoers_tmp}"
if ! visudo -cf "${sudoers_tmp}"; then
  printf 'install: visudo отклонил файл — ничего не установлено\n' >&2
  exit 2
fi

# 1-3. программа и каталоги.
install -o root -g root -m 0755 "${program_src}" "${HW_SBIN_DIR}/hw-root-apply"
install -o root -g root -m 0440 "${sudoers_tmp}" "${HW_SUDOERS_FILE}"
install -d -o root -g root -m 0700 "${HW_ROOT_DIR}"
install -d -o root -g root -m 0700 "${HW_LOG_OUT_DIR}"
touch "${HW_ROOT_DIR}/lock"
chmod 0600 "${HW_ROOT_DIR}/lock"

# 4. ключ: печатается только публичная часть.
if [ ! -f "${HW_ROOT_DIR}/deploy_key" ]; then
  ssh-keygen -t ed25519 -N '' -f "${HW_ROOT_DIR}/deploy_key" -C 'hw-root-apply' >/dev/null
fi
printf '== публичный ключ (добавить на GitHub deploy key БЕЗ --allow-write):\n'
cat "${HW_ROOT_DIR}/deploy_key.pub"

# 5. known_hosts.
if ! ssh-keyscan github.com > "${HW_ROOT_DIR}/known_hosts" 2>/dev/null || [ ! -s "${HW_ROOT_DIR}/known_hosts" ]; then
  printf 'install: ПРЕДУПРЕЖДЕНИЕ: ssh-keyscan не ответил — перезапустите install.sh --apply, когда будет сеть\n' >&2
fi

# 6. проверка результата установки; иначе отказ.
check_owner_mode "${HW_SBIN_DIR}"
check_owner_mode "${HW_SBIN_DIR}/hw-root-apply"
check_owner_mode "${HW_SUDOERS_FILE}"

# 7. клон: когда ключ уже добавлен; при повторном запуске пропускается.
if [ ! -d "${HW_ROOT_DIR}/repo" ]; then
  if GIT_SSH_COMMAND="${git_ssh}" git clone --quiet --origin origin "${HW_REPO_URL}" "${HW_ROOT_DIR}/repo"; then
    printf 'install: ok: клон %s готов\n' "${HW_ROOT_DIR}/repo"
  else
    printf 'install: клон не удался — добавьте deploy key (п.4) и перезапустите sudo bash install.sh --apply\n' >&2
    exit 4
  fi
else
  printf 'install: ok: клон уже есть: %s\n' "${HW_ROOT_DIR}/repo"
fi
printf 'install: готово. Проверка: sudo hw-root-apply ollama-cpuweight (сухо), потом --apply\n'
