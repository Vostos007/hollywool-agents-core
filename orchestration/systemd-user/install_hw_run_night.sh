#!/usr/bin/env bash
# Установка ночного цикла hw-run (ставит координатор после слияния и выпуска;
# воркер хост не трогает). Не запускать из задачи разработки.
set -euo pipefail

unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"
cp "$(dirname "$0")/hw-run-night.service" "$unit_dir/"
cp "$(dirname "$0")/hw-run-night.timer" "$unit_dir/"
# Утренний такт доставки тревог сторожа (реестр регулярных дел, TruthSource #189).
cp "$(dirname "$0")/hw-run-duties-check.service" "$unit_dir/"
cp "$(dirname "$0")/hw-run-duties-check.timer" "$unit_dir/"
systemctl --user daemon-reload
systemctl --user enable --now hw-run-night.timer
systemctl --user enable --now hw-run-duties-check.timer
