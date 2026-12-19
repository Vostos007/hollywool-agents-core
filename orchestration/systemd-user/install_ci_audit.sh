#!/usr/bin/env bash
# Установка суточного сторожа платных раннеров CI (ставит координатор после
# слияния; воркер хост не трогает).
set -euo pipefail

unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"
cp "$(dirname "$0")/ci-paid-audit.service" "$unit_dir/"
cp "$(dirname "$0")/ci-paid-audit.timer" "$unit_dir/"
systemctl --user daemon-reload
systemctl --user enable --now ci-paid-audit.timer
