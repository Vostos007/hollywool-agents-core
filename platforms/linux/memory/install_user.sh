#!/bin/bash
# Сырьё агента уходит с tmpfs (/tmp — это ОЗУ) на диск. Запуск от рабочего пользователя, без root:
#   bash install_user.sh          — идемпотентно, печатает что сделал.
#   1. ~/.config/environment.d/10-tmp.conf: CLAUDE_CODE_TMPDIR (корень claude-<uid>, включая
#      scratchpad — бинарь 2.1.272 читает переменную первой), TMPDIR, PIP_CACHE_DIR, UV_CACHE_DIR.
#      Юниты пользователя видят их после daemon-reload и своего следующего запуска; в живой
#      менеджер кладутся set-environment без рестарта (рестарт orca-worker — отдельное слово).
#   2. ~/.config/user-tmpfiles.d/tmp.conf: на диске никто не убирает — уборку ведёт
#      пользовательский systemd-tmpfiles-clean.timer (в Debian 13 он есть, выключен).
#   3. ~/.local/bin/hw читает тот же environment.d-файл: интерактивная оболочка environment.d не читает.
set -eu

conf="$HOME/.config/environment.d/10-tmp.conf"
install -d "$HOME/.config/environment.d" "$HOME/.config/user-tmpfiles.d" \
  "$HOME/.cache/claude-tmp" "$HOME/.cache/tmp" "$HOME/.cache/pip" "$HOME/.cache/uv"
chmod 700 "$HOME/.cache/claude-tmp" "$HOME/.cache/tmp"

# environment.d не раскрывает %h — путь полный; файл в формате KEY=VALUE, его же читает hw.
cat > "$conf" <<EOF
# сырьё агента на диск, не в /tmp (ОЗУ) — hollywool-agents platforms/linux/memory
CLAUDE_CODE_TMPDIR=$HOME/.cache/claude-tmp
TMPDIR=$HOME/.cache/tmp
PIP_CACHE_DIR=$HOME/.cache/pip
UV_CACHE_DIR=$HOME/.cache/uv
EOF
echo "записан $conf"

cat > "$HOME/.config/user-tmpfiles.d/tmp.conf" <<'EOF'
# уборка сырья агента на диске — hollywool-agents platforms/linux/memory
# d — каталог создаётся при старте менеджера, если его нет (TMPDIR на пустой путь ломает mktemp);
# claude-tmp: сессии живут днями, возраст неделя; tmp: три дня. 0700 — Claude требует приватный корень.
d %h/.cache/claude-tmp 0700 - - 7d
d %h/.cache/tmp 0700 - - 3d
EOF
echo "записан ~/.config/user-tmpfiles.d/tmp.conf"

systemctl --user daemon-reload
# в живой менеджер — без рестарта юнитов; имена переменных, не значения
while IFS='=' read -r key value; do
  case "$key" in ''|'#'*) continue ;; esac
  systemctl --user set-environment "$key=$value"
  echo "менеджер пользователя: $key задан"
done < "$conf"
systemctl --user enable --now systemd-tmpfiles-clean.timer
echo "таймер пользователя systemd-tmpfiles-clean: включён"
# setup — создание каталогов из d-строк при каждом старте менеджера (после перезагрузки)
systemctl --user enable systemd-tmpfiles-setup.service
systemd-tmpfiles --user --create
echo "systemd-tmpfiles-setup пользователя: включён, каталоги созданы"

echo "== проверка"
systemctl --user show-environment | /usr/bin/grep -c 'CLAUDE_CODE_TMPDIR=\|^TMPDIR=' | sed 's/^/переменных в менеджере: /'
systemctl --user list-timers systemd-tmpfiles-clean.timer --no-pager | head -n 2
