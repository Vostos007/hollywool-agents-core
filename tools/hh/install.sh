#!/usr/bin/env bash
# H_H installer: venv + committed-HEAD release + systemd --user units.
# Ставит окружение, экспортирует закоммиченный HEAD в ~/.local/share/hh/releases/<sha>/
# и переключает симлинк ~/.local/share/hh/current; юниты работают всегда через
# current, а не через чекаут: удалённый worktree больше не может оставить бота
# без кода (инцидент 20.11.2026). Ничего не запускает и не включает: старт и
# enable - решение владельца. Повторный запуск обновляет юниты с нашим маркером
# и отказывается трогать чужие. Грязное рабочее дерево — отказ: ставится только
# то, что закоммичено.
#
# `install.sh --print-units` только печатает юниты в stdout (для проверок):
# без git, без venv, без hw-secrets, без записей на диск.
set -euo pipefail

MARKER="# managed-by: hollywool-agents tools/hh/install.sh"
SLACK_SDK_PIN="3.42.0"
HH_HOME="$HOME/.local/share/hh"
STATE_DIR="$HOME/.local/state/hh"
UNIT_DIR="$HOME/.config/systemd/user"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Корень репозитория, из которого ставим (сам скрипт лежит в tools/hh).
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
# Юниты всегда запускают код через стабильный симлинк, не через чекаут.
CURRENT="$HH_HOME/current"

PRINT_ONLY=0
if [ "${1:-}" = "--print-units" ]; then
  PRINT_ONLY=1
fi

if [ "$PRINT_ONLY" -eq 0 ]; then
  if ! git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "отказ: $REPO_ROOT — не git-репозиторий, ставить нечего" >&2
    exit 1
  fi
  if [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]; then
    echo "отказ: рабочее дерево грязное. Устанавливается только закоммиченный HEAD: закоммить или почисти (git status --porcelain пуст)" >&2
    exit 1
  fi
  for name in hh-listener.service hh-wrapup.service hh-wrapup.timer \
              hh-watchdog.service hh-watchdog.timer hh-notify@.service; do
    target="$UNIT_DIR/$name"
    if [ -e "$target" ] && ! grep -qF "hollywool-agents tools/hh" "$target"; then
      echo "отказ: $target существует и не наш (маркера нет)" >&2
      exit 1
    fi
  done
  UNIT_PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
  for executable in claude hw-run; do
    resolved="$(PATH="$UNIT_PATH" command -v "$executable" || true)"
    if [ -z "$resolved" ]; then
      echo "отказ: $executable не найден в PATH юнитов: $UNIT_PATH" >&2
      exit 1
    fi
    echo "$executable: $resolved"
    if [ "$executable" = claude ]; then
      PATH="$UNIT_PATH" "$resolved" --version
    fi
  done
  HW_SECRETS="$(command -v hw-secrets || true)"
  if [ -z "$HW_SECRETS" ]; then
    for candidate in "$HOME/.local/bin/hw-secrets" "$HOME/bin/hw-secrets"; do
      [ -x "$candidate" ] && HW_SECRETS="$candidate" && break
    done
  fi
  if [ -z "$HW_SECRETS" ]; then
    echo "hw-secrets не найден (нужен bootstrap репозитория hollywool-agents)" >&2
    exit 1
  fi

  echo "1/5 venv: $HH_HOME/venv (slack_sdk==$SLACK_SDK_PIN)"
  if [ ! -x "$HH_HOME/venv/bin/python" ]; then
    python3 -m venv "$HH_HOME/venv"
  fi
  "$HH_HOME/venv/bin/pip" install --quiet "slack_sdk==$SLACK_SDK_PIN"
  chmod +x "$SCRIPT_DIR/hh-say"
  # PR-1a: the hh-ticket shim gets the same executable wiring as hh-say
  # (git already carries the bit; the chmod survives a checkout that lost it).
  chmod +x "$SCRIPT_DIR/hh-ticket"

  echo "2/5 каталог состояния: $STATE_DIR (0700)"
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"

  echo "3/5 релиз из закоммиченного HEAD"
  SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  SHA="${SHA:0:12}"
  RELEASE_DIR="$HH_HOME/releases/$SHA"
  mkdir -p "$RELEASE_DIR"
  git -C "$REPO_ROOT" archive HEAD tools/hh tools/hw_secrets.py | tar -x -C "$RELEASE_DIR"
  # Атомарное переключение current: новый симлинк создаётся рядом и
  # переименовывается на место — бот никогда не видит отсутствующего пути.
  TMP_LINK="$HH_HOME/.current.new.$$"
  ln -sfn "$RELEASE_DIR" "$TMP_LINK"
  mv -Tf "$TMP_LINK" "$HH_HOME/current"
  echo "релиз: $RELEASE_DIR (current -> $SHA)"

  echo "4/5 юниты: $UNIT_DIR"
  install_unit() {
    local name="$1" body="$2" target="$UNIT_DIR/$1"
    mkdir -p "$UNIT_DIR"
    if [ -e "$target" ] && ! grep -qF "hollywool-agents tools/hh" "$target"; then
      echo "отказ: $target существует и не наш (маркера нет)" >&2
      exit 1
    fi
    {
      printf '%s\n' "$MARKER"
      printf '%b\n' "$body"
    } > "$target"
  }

  echo "5/5 чистка старых релизов (остаются 5 новых + current)"
  keep=5
  seen=0
  for dir in $(ls -1dt "$HH_HOME/releases"/*/ 2>/dev/null || true); do
    seen=$((seen + 1))
    if [ "$seen" -gt "$keep" ] && [ "${dir%/}" != "$RELEASE_DIR" ]; then
      rm -rf "$dir"
      echo "удалён старый релиз: ${dir%/}"
    fi
  done
fi

# Юниты запускают МОДУЛИ (python -m tools.hh.listener) из стабильного релиза
# (~/.local/share/hh/current — симлинк на releases/<sha>): рабочий каталог и
# PYTHONPATH слушателя и wrap-up тоже через current. Уведомители запускаются
# из того же каталога, но с чистым окружением и только токеном бота.
emit_notice_service() {
  local name="$1" description="$2" python_bin="$3" module="$4"
  printf '%s\n' "$name"
  printf '%b\n' "[Unit]
Description=$description
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
UMask=0077
WorkingDirectory=$CURRENT
Environment=HW_SECRETS_ALLOW_PROD=1
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$python_bin $CURRENT/tools/hw_secrets.py run --project shared-services --env prod --clean-env --source /slack:SLACK_BOT_TOKEN -- $python_bin -m $module
"
}

emit_units() {
  local python_bin="$1" hw_secrets="${2:-}"
  local runner=""
  if [ -n "$hw_secrets" ]; then
    runner="$hw_secrets run --project shared-services --env prod --path /slack --direct --strict --require SLACK_BOT_TOKEN --require SLACK_APP_TOKEN -- "
  fi

  printf '%s\n' "hh-listener.service"
  printf '%b\n' "[Unit]
Description=H_H Slack listener (Socket Mode)
After=network-online.target
Wants=network-online.target
OnFailure=hh-notify@%n.service
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
LimitNOFILE=8192
WorkingDirectory=$CURRENT
Environment=HW_SECRETS_ALLOW_PROD=1
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONPATH=$CURRENT
ExecStart=$runner$python_bin -m tools.hh.listener
Restart=always
RestartMode=direct
RestartSec=5
"

  printf '%s\n' "hh-wrapup.service"
  printf '%b\n' "[Unit]
Description=H_H wrap-up turn (21:00 MSK)

[Service]
Type=oneshot
WorkingDirectory=$CURRENT
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONPATH=$CURRENT
ExecStart=$python_bin -m tools.hh.wrapup
"

  printf '%s\n' "hh-wrapup.timer"
  printf '%b\n' "[Unit]
Description=H_H wrap-up timer (21:00 Europe/Moscow)

[Timer]
OnCalendar=*-*-* 21:00:00 Europe/Moscow
Persistent=true

[Install]
WantedBy=timers.target
"

  emit_notice_service hh-watchdog.service "H_H listener watchdog" "$python_bin" tools.hh.watchdog
  emit_notice_service hh-notify@.service "H_H listener failure notice" "$python_bin" "tools.hh.failure_notify %i"

  printf '%s\n' "hh-watchdog.timer"
  printf '%b\n' "[Unit]
Description=H_H watchdog timer (every 5 minutes)

[Timer]
OnCalendar=*-*-* *:00/5:00
Persistent=true

[Install]
WantedBy=timers.target
"
}

if [ "$PRINT_ONLY" -eq 1 ]; then
  emit_units "$HOME/.local/share/hh/venv/bin/python" ""
  exit 0
fi

PYTHON="$HH_HOME/venv/bin/python"
emit_units "$PYTHON" "$HW_SECRETS" | {
  name=""
  body=""
  while IFS= read -r line; do
    case "$line" in
      hh-*.service|hh-*.timer)
        [ -n "$name" ] && install_unit "$name" "$body"
        name="$line"
        body=""
        ;;
      *) body="${body}${line}\n" ;;
    esac
  done
  [ -n "$name" ] && install_unit "$name" "$body"
}

echo "systemd --user daemon-reload (без start/enable)"
systemctl --user daemon-reload || true

cat <<'EOF'

Готово. Юниты написаны, но НЕ запущены и НЕ включены. Когда решишь запускать:

  systemctl --user enable --now hh-listener.service   # слушатель
  systemctl --user enable --now hh-wrapup.timer       # итог дня в 21:00 МСК
  systemctl --user enable --now hh-watchdog.timer     # проверка слушателя раз в 5 минут

Код бота живёт в ~/.local/share/hh/current (симлинк на releases/<sha>);
юниты ссылаются только на current, повторная установка переключает симлинк
на новый закоммиченный релиз. Токены слушатель берёт только из окружения,
которое вколачивает hw-secrets (Shared Services / Production / /slack).
Доступ к prod разрешён владельцем только для этого запуска и только папки /slack.
EOF
