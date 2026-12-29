#!/bin/sh
# Установка сторожа лимитов Orca и keyring в systemd --user.
# По образцу hw-capacity-sample-install.sh: только копирует файлы и печатает
# дальнейшие шаги — systemctl не вызывает, ничего не включает и не запускает.
# Перед копированием проверяет настоящую цель ExecStart установленного юнита —
# путь из самого hw-quota-watchdog.service: %h раскрывается домашним каталогом
# из passwd (getent; расхождение $HOME с passwd без явной тестовой подмены —
# отказ, ревью job-20261229T182739-28a846, п.2), а не какой-то другой чекаут;
# цель обязана быть читаемым обычным файлом ([ -f ] && [ -r ]);
# --allow-missing-target ослабляет проверку цели до предупреждения (тесты).
# Существующие записи в каталоге юнитов — включая маски /dev/null,
# висячие и любые симлинки, не-файлы и чужое содержимое без строки managed-by —
# не перезаписываются: отказ.
# Запускать владельцу (или координатору после ревью), когда решит.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
dest="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
managed='# managed-by: hollywool-agents hw-quota-watchdog'
allow_missing_target=0
if [ "${1:-}" = "--allow-missing-target" ]; then
  allow_missing_target=1
elif [ $# -gt 0 ]; then
  echo "Единственный допустимый аргумент: --allow-missing-target (получено: $1)" >&2
  exit 2
fi

# Домашний каталог для %h — как его видит менеджер systemd --user: запись passwd
# текущего пользователя, а не $HOME оболочки. Расхождение — отказ: юнит запустит
# цель из passwd, а проверка из $HOME лгала бы. Тестовая подмена (только она
# отключает сверку): HW_QUOTA_WATCHDOG_TEST_HOME задаёт дом напрямую.
test_home="${HW_QUOTA_WATCHDOG_TEST_HOME:-}"
if [ -n "$test_home" ]; then
  home="$test_home"
else
  if ! home=$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6) \
     || [ -z "$home" ]; then
    echo "ОТКАЗ: домашний каталог uid $(id -u) не найден в passwd — некуда раскрывать %h." >&2
    exit 1
  fi
  if [ "$HOME" != "$home" ]; then
    echo "ОТКАЗ: \$HOME ($HOME) расходится с passwd ($home) — юнит systemd --user запустит цель из passwd." >&2
    echo "  Запустите из оболочки с настоящим домашним каталогом (или подмените в тестах: HW_QUOTA_WATCHDOG_TEST_HOME)." >&2
    exit 1
  fi
fi

# Цель, которую юнит реально запустит: последний аргумент ExecStart из нашего
# service-файла с раскрытым %h. Валидация именно её: HW_QUOTA_WATCHDOG_CHECKOUT
# и прочие подмены пути не участвуют (ревью job-20261229T160935-7b80cf, п.2).
exec_line=$(grep '^ExecStart=' "$here/hw-quota-watchdog.service" | tail -n 1)
exec_target=${exec_line##* }
case "$exec_target" in
  %h/*) exec_target="$home${exec_target#%h}" ;;
esac
if [ ! -f "$exec_target" ] || [ ! -r "$exec_target" ]; then
  if [ "$allow_missing_target" -eq 1 ]; then
    echo "ВНИМАНИЕ: цель ExecStart $exec_target не найдена или не читается (--allow-missing-target): без неё такт юнита упадёт" >&2
  else
    echo "ОТКАЗ: цель ExecStart $exec_target не найдена или не читается (обычный файл? право на чтение?) — такт юнита не сработает." >&2
    echo "  Проверьте чекаут (по умолчанию ~/Dev/hollywool-agents) или запустите с --allow-missing-target." >&2
    exit 1
  fi
fi

mkdir -p "$dest"
for name in hw-quota-watchdog.service hw-quota-watchdog.timer; do
  dst="$dest/$name"
  if [ -L "$dst" ]; then
    echo "ОТКАЗ: $dst — симлинк (маска или подмена), не перезаписываю" >&2
    exit 1
  fi
  if [ -e "$dst" ]; then
    if [ ! -f "$dst" ]; then
      echo "ОТКАЗ: $dst существует, но не обычный файл (маска /dev/null?), не перезаписываю" >&2
      exit 1
    fi
    if ! cmp -s "$here/$name" "$dst" && ! grep -Fxq "$managed" "$dst"; then
      echo "ОТКАЗ: $dst отличается от нашего и без строки managed-by — не перезаписываю" >&2
      exit 1
    fi
  fi
done
install -m 0644 "$here/hw-quota-watchdog.service" "$here/hw-quota-watchdog.timer" "$dest/"
mkdir -p -m 0700 "${XDG_STATE_HOME:-$HOME/.local/state}/hw-run/quota-watchdog"

echo "Скопировано в $dest:"
echo "  hw-quota-watchdog.service"
echo "  hw-quota-watchdog.timer"
echo
echo "Перед включением проверьте:"
echo "  - один такт вручную:"
echo "    python3 $exec_target --dry-run --json"
echo "  - systemd-analyze --user verify hw-quota-watchdog.service hw-quota-watchdog.timer"
echo "  - системный юнит orca-keyring-unlock.service жив и drop-in автоперезапуска"
echo "    применён (root-scripts/orca-keyring-unlock-dropin.sh) — сторож его страхует,"
echo "    но не заменяет"
echo
echo "Дальше вручную:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now hw-quota-watchdog.timer"
