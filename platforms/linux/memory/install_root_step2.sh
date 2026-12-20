#!/bin/bash
# Шаг 2 (ОТДЕЛЬНОЕ решение владельца, после суток наблюдения за шагом 1): swap и убийца.
# Рецепт Chris Down «zswap vs zram»: диск за zram — ловушка (холодное в быстром слое,
# горячее на диске), zram без дискового swap требует раннего убийцы — systemd-oomd по PSI.
#   1. swapoff /swapfile, строка убирается из /etc/fstab (файл остаётся, удалить руками).
#   2. systemctl enable --now systemd-oomd.
#   3. user.slice: ManagedOOMMemoryPressure=kill — под давлением oomd убивает самый тяжёлый
#      cgroup пользователя (панели агентов живут каждая в своём scope).
# Запуск: `sudo bash install_root_step2.sh apply`. Без аргумента — только отчёт. Откат — README.md.
set -eu

MODE="${1:-show}"

if [ "$(id -u)" -ne 0 ]; then
  echo "нужен root: sudo bash $0 $*" >&2
  exit 78
fi

echo "== swap сейчас"
swapon --show
echo "== давление памяти"
cat /proc/pressure/memory
echo "== systemd-oomd"
systemctl is-enabled systemd-oomd || true

# oomd в Debian 13 — отдельный пакет; без него swap трогать нельзя (останемся без убийцы).
if [ ! -f /usr/lib/systemd/system/systemd-oomd.service ]; then
  echo "нет systemd-oomd: apt install systemd-oomd, потом повторить. Swap не тронут." >&2
  exit 78
fi

if [ "$MODE" != "apply" ]; then
  echo
  echo "Ничего не изменено. Применить: sudo bash $0 apply"
  exit 0
fi

if swapon --show=NAME --noheadings | /usr/bin/grep -qx /swapfile; then
  swapoff /swapfile
  echo "swapoff /swapfile выполнен"
fi
if /usr/bin/grep -q '^/swapfile' /etc/fstab; then
  cp /etc/fstab "/etc/fstab.bak-$(date +%Y%m%d%H%M%S)"
  sed -i '/^\/swapfile/d' /etc/fstab
  echo "/etc/fstab: строка /swapfile убрана (копия рядом)"
fi

install -d /etc/systemd/system/user.slice.d
cat > /etc/systemd/system/user.slice.d/oomd.conf <<'EOF'
# HW work: под давлением памяти oomd убивает самый тяжёлый cgroup пользователя
# (hollywool-agents platforms/linux/memory, шаг 2)
[Slice]
ManagedOOMMemoryPressure=kill
EOF
systemctl daemon-reload
systemctl enable --now systemd-oomd
echo "systemd-oomd включён, user.slice под ManagedOOMMemoryPressure=kill"

echo "== после"
swapon --show
oomctl
