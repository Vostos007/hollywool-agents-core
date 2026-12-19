#!/usr/bin/env bash
# HW work: раннерам CI отдаётся свой cgroup (Delegate), чтобы hw-permit гасил прогон и проверял пустоту через ядро.
# Без --apply: для каждого раннера показывает cgroup, Delegate, drop-in, проверку делегирования и занятость. Ничего не меняет.
# С --apply: пишет drop-in 60-hw-cgroup-delegate.conf (чужой drop-in не трогает), один daemon-reload,
# перезапускает раннер только если он free в первой проверке (по всем, пауза 15 с) и во второй, выполняемой
# непосредственно перед restart именно этого юнита; проверяет чтением. Drop-in не пишется через симлинк.
# Занятость: busy (есть Runner.Worker) / free (есть Runner.Listener, Worker нет) / unknown (любая ошибка чтения).
# Перезапуск только при free. busy и unknown пропускаются: повторный --apply позже доделывает остальные.
# Уже настроенный юнит (drop-in совпадает, live-проверка проходит) не перезапускается. Loyalty, Dashboard, fundup не трогаются.
# Остаточный риск, принят координатором для dev-CI: окно — от последней проверки именно этого юнита (она идёт
# непосредственно перед его restart) до остановки его раннера, доли секунды; взятый в нём прогон CI будет
# прерван и перезапускается повтором. Штатного drain у раннера нет (RunnerService шлёт SIGINT, задание отменяется).
# Список созданных файлов: /var/lib/hw-root-apply/runner-cgroup-delegate.created (по одному пути на строку, дописывается).
# Откат: sudo hw-root-apply runner-cgroup-delegate-rollback --apply
set -uo pipefail
UNITS="github-runner github-runner-2 github-runner-3 github-runner-4 github-runner-agents github-runner-agents-2 github-runner-hollywool-ru github-runner-skills github-runner-truthsource"
CG=/sys/fs/cgroup
CREATED=/var/lib/hw-root-apply/runner-cgroup-delegate.created
PAUSE=15
CONF='[Service]
# HW_CGROUP_DELEGATE_v1 — свой cgroup на прогон: hw-permit гасит и проверяет пустоту через ядро (02.11.2026)
Delegate=cpu memory pids
DelegateSubgroup=main'
APPLY=0
case "${1:-}" in
  "") ;;
  --apply) APPLY=1 ;;
  *) echo "Единственный аргумент: --apply" >&2; exit 2 ;;
esac

sv() { systemctl show "$1.service" -p "$2" --value 2>/dev/null || echo '?'; }
dropin() { echo "/etc/systemd/system/$1.service.d/60-hw-cgroup-delegate.conf"; }
cgdir() { local c; c=$(sv "$1" ControlGroup); if [ -n "$c" ] && [ "$c" != '?' ]; then echo "$CG$c"; fi; }
# none | same | foreign
dropin_state() {
  local f; f=$(dropin "$1")
  if [ ! -f "$f" ]; then echo none
  elif [ "$(cat "$f" 2>/dev/null)" = "$CONF" ]; then echo same
  else echo foreign; fi
}
# busy | free | unknown:<причина>
scan() {
  local d f p c procs list why="" worker=0 listener=0
  d=$(cgdir "$1")
  [ -n "$d" ] || { echo "unknown:ControlGroup не получен"; return; }
  [ -d "$d" ] || { echo "unknown:нет каталога $d"; return; }
  if ! list=$(find "$d" -name cgroup.procs 2>/dev/null); then why="find с ошибкой"; fi
  [ -n "$list" ] || { echo "unknown:${why:-нет cgroup.procs}"; return; }
  while IFS= read -r f; do
    if ! procs=$(cat "$f" 2>/dev/null); then why="не читается $f"; continue; fi
    for p in $procs; do
      if c=$(cat "/proc/$p/comm" 2>/dev/null); then
        case "$c" in Runner.Worker) worker=1 ;; Runner.Listener) listener=1 ;; *) ;; esac
      elif [ -d "/proc/$p" ]; then why="не читается /proc/$p/comm"; fi
    done
  done <<< "$list"
  if [ "$worker" = 1 ]; then echo busy
  elif [ -n "$why" ]; then echo "unknown:$why"
  elif [ "$listener" = 0 ]; then echo "unknown:нет Runner.Listener"
  else echo free; fi
}
# Целевое состояние живого юнита; причины в VWHY.
VWHY=""
verify() {
  local u=$1 usr d c f p dc procs found=0
  VWHY=""
  [ "$(sv "$u" Delegate)" = yes ] || VWHY="$VWHY Delegate=$(sv "$u" Delegate)"
  dc=$(sv "$u" DelegateControllers)
  for c in cpu memory pids; do case " $dc " in *" $c "*) ;; *) VWHY="$VWHY DelegateControllers-без-$c" ;; esac; done
  [ "$(sv "$u" DelegateSubgroup)" = main ] || VWHY="$VWHY Subgroup=$(sv "$u" DelegateSubgroup)"
  [ "$(systemctl is-active "$u.service" 2>/dev/null || true)" = active ] || VWHY="$VWHY не-active"
  usr=$(sv "$u" User); usr=${usr:-root}
  d=$(cgdir "$u")
  if [ -z "$d" ] || [ ! -d "$d" ]; then VWHY="$VWHY нет-cgroup"; return 1; fi
  for c in cpu memory pids; do
    case " $(cat "$d/cgroup.controllers" 2>/dev/null) " in *" $c "*) ;; *) VWHY="$VWHY controllers-без-$c" ;; esac
  done
  for f in "$d" "$d/cgroup.procs" "$d/cgroup.subtree_control"; do
    [ "$(stat -c %U "$f" 2>/dev/null || echo '?')" = "$usr" ] || VWHY="$VWHY владелец-${f#"$d"}/=$(stat -c %U "$f" 2>/dev/null || echo '?')"
  done
  if [ -d "$d/main" ]; then
    if procs=$(cat "$d/main/cgroup.procs" 2>/dev/null); then
      for p in $procs; do [ "$(cat "/proc/$p/comm" 2>/dev/null || true)" = Runner.Listener ] && found=1; done
      [ "$found" = 1 ] || VWHY="$VWHY в-main-нет-Runner.Listener"
    else VWHY="$VWHY main/cgroup.procs-не-читается"; fi
  else VWHY="$VWHY нет-подгруппы-main"; fi
  if procs=$(cat "$d/cgroup.procs" 2>/dev/null); then
    [ -z "$procs" ] || VWHY="$VWHY процессы-в-корне-юнита"
  else VWHY="$VWHY cgroup.procs-не-читается"; fi
  [ -z "$VWHY" ]
}
show() {
  local u live
  for u in $UNITS; do
    if verify "$u"; then live=OK; else live="нет:$VWHY"; fi
    printf '   %-30s cgroup=%s Delegate=%s Subgroup=%s dropin=%s live=%s busy=%s\n' "$u" "$(sv "$u" ControlGroup)" \
      "$(sv "$u" Delegate)" "$(sv "$u" DelegateSubgroup)" "$(dropin_state "$u")" "$live" "$(scan "$u")"
  done
}

echo "== сейчас:"; show
if [ "$APPLY" = 0 ]; then
  echo "== сухой прогон. Будет: drop-in для юнитов без него (чужой drop-in пропускается как FAIL), daemon-reload,"
  echo "== restart только free: проверка по всем, пауза ${PAUSE} с, вторая проверка перед restart каждого; busy и unknown пропускаются; уже OK не трогаются."
  echo "== Применить: sudo hw-root-apply runner-cgroup-delegate --apply"
  exit 0
fi

L_OK=""; L_ALREADY=""; L_BUSY=""; L_UNK=""; L_FAIL=""; RC=0; TODO=""; CAND=""
for u in $UNITS; do
  f=$(dropin "$u")
  if [ -L "$(dirname "$f")" ] || [ -L "$f" ]; then
    echo "FAIL: $u: симлинк на пути drop-in ($f)"; L_FAIL="$L_FAIL $u(симлинк)"; RC=1; continue
  fi
  case "$(dropin_state "$u")" in
    foreign) echo "чужой drop-in, пропущен: $f"; L_FAIL="$L_FAIL $u(чужой-drop-in)"; RC=1; continue ;;
    same) if verify "$u"; then echo "уже OK: $u"; L_ALREADY="$L_ALREADY $u"; continue; fi ;;
    *)
      if ! { mkdir -p "$(dirname "$CREATED")" && { grep -qxF "$f" "$CREATED" 2>/dev/null || echo "$f" >> "$CREATED"; } \
             && mkdir -p "$(dirname "$f")" && printf '%s\n' "$CONF" > "$f"; }; then
        echo "FAIL: $u: запись drop-in"; L_FAIL="$L_FAIL $u(запись)"; RC=1; continue
      fi ;;
  esac
  TODO="$TODO $u"
done
if [ -n "$TODO" ]; then
  if ! systemctl daemon-reload; then echo "FAIL: daemon-reload"; exit 1; fi
fi

note_skip() { # <unit> <состояние scan>
  case "$2" in
    busy) L_BUSY="$L_BUSY $1" ;;
    *) L_UNK="$L_UNK $1($2)"; echo "unknown: $1: ${2#unknown:}" ;;
  esac
}
for u in $TODO; do
  s=$(scan "$u")
  if [ "$s" = free ]; then CAND="$CAND $u"; else note_skip "$u" "$s"; fi
done
if [ -n "$CAND" ]; then sleep "$PAUSE"; fi

for u in $CAND; do
  s=$(scan "$u")   # вторая проверка — сразу перед restart этого юнита, между ними ничего нет
  if [ "$s" != free ]; then note_skip "$u" "$s"; continue; fi
  if ! systemctl restart "$u.service"; then echo "FAIL: $u: restart"; L_FAIL="$L_FAIL $u(restart)"; RC=1; continue; fi
  n=0
  until verify "$u" || [ "$n" -ge 10 ]; do sleep 2; n=$((n + 1)); done
  if verify "$u"; then echo "OK: $u"; L_OK="$L_OK $u"
  else echo "FAIL: $u:$VWHY"; L_FAIL="$L_FAIL $u(проверка)"; RC=1; fi
done

echo "== после:"; show
echo "== итог:"
echo "   OK:       ${L_OK:- -}"
echo "   уже OK:   ${L_ALREADY:- -}"
echo "   занят (повтори --apply позже): ${L_BUSY:- -}"
echo "   unknown (повтори --apply позже): ${L_UNK:- -}"
echo "   FAIL:     ${L_FAIL:- -}"
exit $RC
