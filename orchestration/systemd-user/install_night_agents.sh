#!/usr/bin/env bash
# Установка dispatch ночного полного набора и утренней строки итога (ставит
# координатор после слияния и выпуска; воркер хост не трогает). Не запускать
# из задачи разработки. По образцу install_hw_run_night.sh.
set -euo pipefail

unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"

# Заменяемый юнит сначала сохраняется: <имя>.pre-night-agents.bak рядом.
install_unit() {
  local name="$1"
  if [ -f "$unit_dir/$name" ]; then
    cp "$unit_dir/$name" "$unit_dir/$name.pre-night-agents.bak"
    echo "сохранена копия: $unit_dir/$name.pre-night-agents.bak"
  fi
  cp "$(dirname "$0")/$name" "$unit_dir/"
}

install_unit hw-nightly-dispatch.service
install_unit hw-nightly-dispatch.timer
install_unit hw-nightly-dispatch-shopware.service
install_unit hw-nightly-dispatch-shopware.timer
install_unit hw-nightly-dispatch-ru.service
install_unit hw-nightly-dispatch-ru.timer
install_unit hw-nightly-refresh.service
install_unit hw-nightly-refresh.timer
install_unit hw-night-verdict.service
install_unit hw-night-verdict.timer
systemctl --user daemon-reload
# Keep nightly coverage independent of the public copy.
systemctl --user enable --now hw-nightly-dispatch.timer
systemctl --user enable --now hw-nightly-dispatch-shopware.timer
systemctl --user enable --now hw-nightly-dispatch-ru.timer
systemctl --user enable --now hw-nightly-refresh.timer
systemctl --user enable --now hw-night-verdict.timer
