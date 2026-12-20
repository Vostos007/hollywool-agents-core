#!/bin/bash
# Память HW work: /tmp живёт в ОЗУ (tmpfs), его страницы уходят в swap и забивают его.
# Готовые рецепты сообщества, ничего своего:
#   1. /etc/tmpfiles.d/tmp.conf     — возраст файлов в /tmp один день (Debian ставит десять),
#                                      каталоги живых сессий Claude Code исключены (x /tmp/claude-*).
#   2. systemd-tmpfiles-clean.timer — тик раз в час вместо раза в сутки (drop-in).
#   3. tmp.mount                     — потолок tmpfs 4 ГБ вместо половины ОЗУ (drop-in, remount).
# Запуск владельцем: `sudo bash install_root.sh` — только отчёт, ничего не меняет;
#                    `sudo bash install_root.sh apply [--age 1d]` — применяет и печатает что сделал.
# Откат — README.md рядом. Шаг про swap и systemd-oomd — install_root_step2.sh, отдельное решение.
set -eu

MODE="${1-show}"
ORIGINAL_ARGS="$*"
AGE="1d"
CAP="4G"
CAP_BYTES=$((4 * 1024 * 1024 * 1024))

# Разбор аргументов и проверка ввода — до любых записей и до проверки root:
# кривой возраст — сразу отказ, ничего не пишем.
case "$MODE" in
  show|apply) ;;
  *) echo "режим: show (по умолчанию) или apply [--age 1d]" >&2; exit 2 ;;
esac
if [ "$#" -gt 0 ]; then shift; fi
age_seen=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --age)
      if [ "$age_seen" -eq 1 ] || [ "$#" -lt 2 ]; then
        echo "--age: нужно одно значение (например, 1d)" >&2
        exit 2
      fi
      AGE="$2"
      age_seen=1
      shift 2
      ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
done
# Возраст как в tmpfiles.d(5): число и суффикс s|m|h|d|w (без суффикса — секунды).
if ! [[ "$AGE" =~ ^[0-9]+[smhdw]?$ ]]; then
  echo "возраст '$AGE' не годится: число и суффикс s|m|h|d|w (например, 1d), см. tmpfiles.d(5)" >&2
  exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "нужен root: sudo bash $0 $ORIGINAL_ARGS" >&2
  exit 78
fi
if ! findmnt -n -o FSTYPE /tmp | /usr/bin/grep -qx tmpfs; then
  echo "/tmp не tmpfs — этот скрипт не нужен" >&2
  exit 78
fi

report() {
  echo "== /tmp сейчас"
  df -h /tmp | tail -n 1
  echo "== самое большое в /tmp (верхний уровень)"
  du -xsh /tmp/* /tmp/.[!.]* 2>/dev/null | sort -rh | head -n 12
  echo "== записи верхнего уровня старше суток, по владельцу"
  python3 - <<'PY'
import os, time, collections, pwd
now = time.time()
by = collections.Counter()
for name in os.listdir('/tmp'):
    path = '/tmp/' + name
    try:
        st = os.lstat(path)
    except OSError:
        continue
    if (now - max(st.st_mtime, st.st_ctime, st.st_atime)) < 86400:
        continue
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    by[owner] += 1
for owner, count in by.most_common():
    print(f"  {owner}: {count}")
PY
  echo "== память"
  free -m | head -n 3
  echo "== таймер уборки"
  systemctl list-timers systemd-tmpfiles-clean.timer --no-pager | head -n 2
}

if [ "$MODE" = "show" ]; then
  report
  echo
  echo "Ничего не изменено. Применить: sudo bash $0 apply [--age 1d]"
  exit 0
fi
# Атомарная запись: временный файл в той же папке (та же ФС → rename),
# затем mv — читатель видит либо старый файл, либо новый, никогда половину.
write_file() {
  dest=$1
  install -d "$(dirname "$dest")"
  tmp=$(mktemp "$(dirname "$dest")/.${dest##*/}.XXXXXX") || return 1
  cat > "$tmp" || { rm -f "$tmp"; return 1; }
  chmod 644 "$tmp"
  mv -f "$tmp" "$dest" || { rm -f "$tmp"; return 1; }
}

echo "==== ДО"
report

# 1. Возраст уборки /tmp. Имя файла то же, что в /usr/lib/tmpfiles.d — оно перекрывает
# системный. Строки x — исключение из уборки по возрасту: сырьё живых сессий Claude Code
# (scratchpad, журналы фоновых задач) снимает сам пользователь через user-tmpfiles.d.
install -d /etc/tmpfiles.d
write_file /etc/tmpfiles.d/tmp.conf <<EOF
# HW work: /tmp в ОЗУ, поэтому возраст ${AGE} вместо 10d (hollywool-agents platforms/linux/memory).
q /tmp 1777 root root ${AGE}
q /var/tmp 1777 root root 30d
# сырьё живых сессий Claude Code: не по возрасту, убирает пользователь (user-tmpfiles.d)
x /tmp/claude-[0-9]*
EOF
echo "записан /etc/tmpfiles.d/tmp.conf (возраст ${AGE})"

# 2. Таймер уборки раз в час. По man systemd.timer пустое присваивание
# OnUnitActiveSec= сбрасывает весь список расписаний: монотонные и календарные,
# включая штатный OnBootSec (15 минут после загрузки). Без OnBootSec у таймера
# только с OnUnitActiveSec нет первой точки отсчёта. 19.11.2026
# так и вышло: NEXT/LAST «-», ни одного запуска за 20 дней, /tmp (tmpfs 4G) забит
# на 100%. Поэтому после сброса OnBootSec возвращается, плюс абсолютное почасовое
# расписание (OnCalendar), а Persistent=true догоняет пропущенный тик, пока машина
# была выключена.
write_file /etc/systemd/system/systemd-tmpfiles-clean.timer.d/hourly.conf <<'EOF'
[Timer]
OnUnitActiveSec=
OnBootSec=15min
OnUnitActiveSec=1h
OnCalendar=hourly
Persistent=true
EOF
systemctl daemon-reload
systemctl restart systemd-tmpfiles-clean.timer
echo "таймер systemd-tmpfiles-clean: возврат OnBootSec + OnUnitActiveSec=1h + почасовое расписание + Persistent"

# 3. Одна уборка сразу. Код 73 — часть строк не обработана (живые сокеты, на них не взять
# замок): уборка остального прошла, это не отказ. Живой прогон 15.09 упал здесь под set -e.
rc=0
systemd-tmpfiles --clean || rc=$?
if [ "$rc" -ne 0 ] && [ "$rc" -ne 73 ]; then
  echo "systemd-tmpfiles --clean: код $rc" >&2
  exit "$rc"
fi
if [ "$rc" -eq 73 ]; then echo "уборка прошла частично: часть строк не обработана (код 73), см. строки выше"; else echo "уборка выполнена"; fi

# 4. Потолок tmpfs. Remount отказывает, если занято больше потолка, поэтому сперва проверка.
used=$(df --output=used -B1 /tmp | tail -n 1 | tr -d ' ')
if [ "$used" -lt "$CAP_BYTES" ]; then
  install -d /etc/systemd/system/tmp.mount.d
  write_file /etc/systemd/system/tmp.mount.d/override.conf <<EOF
# HW work: потолок /tmp ${CAP} вместо половины ОЗУ (hollywool-agents platforms/linux/memory)
[Mount]
Options=mode=1777,strictatime,nosuid,nodev,size=${CAP},nr_inodes=1m
EOF
  systemctl daemon-reload
  mount -o "remount,size=${CAP}" /tmp
  echo "потолок /tmp: ${CAP} (override.conf + remount)"
else
  echo "потолок ${CAP} НЕ поставлен: в /tmp занято $((used / 1024 / 1024)) МБ. Освободите место и повторите apply."
fi

# 5. Orca — СИСТЕМНАЯ служба с User=<пользователь>: environment.d пользователя ей не виден.
# Тот же файл переменных подключается как EnvironmentFile; каталоги создаются до старта.
# Перезапуск службы здесь не делается: живые полосы упадут — отдельно, в окно без полос.
if [ -f /etc/systemd/system/orca-worker.service ]; then
  worker_user=$(systemctl show orca-worker.service -p User --value)
  worker_home=$(getent passwd "$worker_user" | cut -d: -f6)
  if [ -n "$worker_home" ] && [ -f "$worker_home/.config/environment.d/10-tmp.conf" ]; then
    install -d /etc/systemd/system/orca-worker.service.d
    write_file /etc/systemd/system/orca-worker.service.d/tmp.conf <<EOF2
# HW work: сырьё панелей на диск — тот же файл, что у юнитов пользователя (hollywool-agents platforms/linux/memory)
[Service]
EnvironmentFile=-${worker_home}/.config/environment.d/10-tmp.conf
ExecStartPre=/usr/bin/install -d -m 700 ${worker_home}/.cache/tmp ${worker_home}/.cache/claude-tmp
EOF2
    systemctl daemon-reload
    echo "orca-worker: drop-in tmp.conf записан; применится после: systemctl restart orca-worker (только в окно без полос)"
  else
    echo "orca-worker: у пользователя $worker_user нет environment.d/10-tmp.conf — сначала install_user.sh от него"
  fi
fi

echo "==== ПОСЛЕ"
report
