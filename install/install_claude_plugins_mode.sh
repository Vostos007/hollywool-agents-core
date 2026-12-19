#!/usr/bin/env bash
# Ставит наблюдатель прав файлов состояния плагинов Claude (path unit +
# сервис + скрипт-фиксер). Claude Code переписывает
# known_marketplaces.json и installed_plugins.json с umask запустившего
# процесса (у части лаунчеров 0002); watcher снимает запись группы и
# остальных сразу после такой записи, чтобы файл не оставался 664 между
# обновлениями hw-update. Идемпотентен: повторный запуск переустанавливает
# файлы и заново включает .path. Запускает координатор после слияния и
# выпуска; воркер хост не трогает. Не запускать из задачи разработки.
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
unit_dir="$HOME/.config/systemd/user"
bin_dir="$HOME/.local/bin"
mkdir -p "$unit_dir" "$bin_dir"
install -m 0600 "$here/orchestration/systemd-user/claude-plugins-mode.path" "$unit_dir/"
install -m 0600 "$here/orchestration/systemd-user/claude-plugins-mode.service" "$unit_dir/"
install -m 0700 "$here/tools/claude-plugins-mode.sh" "$bin_dir/claude-plugins-mode"
echo "установлены $unit_dir/claude-plugins-mode.path и $unit_dir/claude-plugins-mode.service (0600)"
echo "установлен $bin_dir/claude-plugins-mode (0700)"
systemctl --user daemon-reload
systemctl --user enable --now claude-plugins-mode.path
echo "включён claude-plugins-mode.path: systemctl --user status claude-plugins-mode.path"
