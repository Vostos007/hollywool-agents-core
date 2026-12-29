#!/bin/sh
# Установка снимка нагрузки хоста (аудит П8/П15) в systemd --user.
# По образцу ci-night-shift-install.sh: только копирует файлы и печатает
# дальнейшие шаги — systemctl не вызывает, ничего не включает и не запускает.
# Запускать владельцу (или координатору после ревью), когда решит.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
dest="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

mkdir -p "$dest"
install -m 0644 "$here/hw-capacity-sample.service" "$here/hw-capacity-sample.timer" "$here/hw-capacity-ramp.service" "$dest/"
mkdir -p -m 0700 "${XDG_STATE_HOME:-$HOME/.local/state}/hw-capacity" "${XDG_STATE_HOME:-$HOME/.local/state}/hw-capacity-ramp"

echo "Скопировано в $dest:"
echo "  hw-capacity-sample.service"
echo "  hw-capacity-sample.timer"
echo "  hw-capacity-ramp.service"
echo
echo "Перед включением проверьте:"
echo "  - скрипт в %h/Dev/hollywool-agents/orchestration/capacity_sample.py — живой"
echo "    чекаут; hw_permit.py лежит рядом с ним (снимок зовёт его status --safe-json)"
echo "  - systemd-analyze --user verify hw-capacity-sample.service hw-capacity-sample.timer"
echo "  - один снимок вручную:"
echo "    python3 ~/Dev/hollywool-agents/orchestration/capacity_sample.py"
echo "    python3 orchestration/capacity_report.py --days 1  (мало данных — пока ряд короткий)"
echo
echo "Дальше вручную:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now hw-capacity-sample.timer"
