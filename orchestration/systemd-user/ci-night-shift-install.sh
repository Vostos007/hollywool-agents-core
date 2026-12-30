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
echo "    Use a dedicated clone. Linked worktrees share origin/main, which other fetches can move during private checks."
echo "    git clone --single-branch --no-tags --branch main --no-checkout https://github.com/Vostos007/shopware.git ~/Dev/shopware-night"
echo "    git -C ~/Dev/shopware-night checkout --detach origin/main"
echo "    Before migrating an existing linked checkout, wait for the service to stop and verify the timer is outside its launch window."
echo "    Preserve the old clean detached checkout with git worktree move to a new private sibling and keep its environment for rollback."
echo "    Stage a verified independent clone beside it, copy the trusted .venv to the same final path and verify the origin, detached SHA and clean tree."
echo "    To roll back while inactive, move the new clone aside and move the old worktree back. Never move a running checkout."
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
