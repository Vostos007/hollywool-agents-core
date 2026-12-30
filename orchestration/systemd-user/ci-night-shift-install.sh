#!/bin/sh
# Установка юнитов ночной смены ci-flow 07 в systemd --user.
# Только копирует файлы и печатает дальнейшие шаги: systemctl не вызывает,
# ничего не включает и не запускает. Запускать владельцу, когда решит.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
dest="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

mkdir -p "$dest"
install -m 0644 "$here/ci-night-shift.service" "$here/ci-night-shift.timer" "$dest/"
mkdir -p "${XDG_STATE_HOME:-$HOME/.local/state}/hw-morning"

echo "Скопировано в $dest:"
echo "  ci-night-shift.service"
echo "  ci-night-shift.timer"
echo
echo "Перед включением проверьте пути в ci-night-shift.service:"
echo "  - %h/Dev/shopware-night — своя копия Shopware для ночи; создать один раз:"
echo "    из чекаута Shopware: git worktree add --detach <эта копия> origin/main"
echo "    The missing Babel wheel requires /usr/local/bin/uv. Install this unit after the matching main commit."
echo "    Rollback: restore the old unit and reload the user manager before reverting the code."
echo "    и окружение рецепта в ней (.venv переживает ночной git clean):"
echo "    cd ~/Dev/shopware-night"
echo "    ~/.pyenv/versions/3.13.12/bin/python3 -m venv ~/Dev/shopware-night/.venv"
echo "    ~/Dev/shopware-night/.venv/bin/python3 -m pip install -e '.[dev]'"
echo "    (после смены зависимостей или [project.scripts] переустановить тем же шагом)"
echo "    (с -e, как дневной CI: без -e пакет src копируется в site-packages и"
echo "    тест импорта только из src падает; копия при -e остаётся чистой, 27.11)"
echo "    браузер Playwright ставит сама смена перед набором (ExecStartPre)."
echo "  - %h/Dev/hollywool-agents-night — копия кода ночи; создать один раз:"
echo "    из чекаута hollywool-agents: git worktree add --detach <эта копия> origin/main"
echo "  - %h/hollywool-state/shopware-db-backup/receipts/offhost_complete.json"
echo "    Read-only receipt from hollywool-shopware-db-pull. A missing or stale receipt fails the backup step."
echo
echo "Дальше вручную:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now ci-night-shift.timer"
