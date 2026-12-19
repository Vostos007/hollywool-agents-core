#!/usr/bin/env bash
# HW work: откат runner-cgroup-delegate. Удаляет только drop-in'ы, перечисленные в
# /var/lib/hw-root-apply/runner-cgroup-delegate.created и содержащие метку HW_CGROUP_DELEGATE_v1.
# Без --apply: показывает, что будет удалено и каких раннеров коснётся. Ничего не меняет.
# С --apply: удаляет файлы, один daemon-reload, перезапускает раннер только если он free в первой проверке
# (по всем, пауза 15 с) и во второй, непосредственно перед restart этого юнита (busy и unknown пропускаются, повторный --apply доделывает), проверяет чтением Delegate=no.
# Остаточный риск, принят координатором для dev-CI: окно — от последней проверки именно этого юнита (она идёт
# непосредственно перед его restart) до остановки его раннера, доли секунды; взятый в нём прогон CI будет
# прерван и перезапускается повтором. Штатного drain у раннера нет (RunnerService шлёт SIGINT, задание отменяется).
# Откат отката: sudo hw-root-apply runner-cgroup-delegate --apply
set -uo pipefail
UNITS="github-runner github-runner-2 github-runner-3 github-runner-4 github-runner-agents github-runner-agents-2 github-runner-hollywool-ru github-runner-skills github-runner-truthsource"
CG=/sys/fs/cgroup
CREATED=/var/lib/hw-root-apply/runner-cgroup-delegate.created
MARK=HW_CGROUP_DELEGATE_v1
PAUSE=15
APPLY=0
case "${1:-}" in
  "") ;;
  --apply) APPLY=1 ;;
  *) echo "Единственный аргумент: --apply" >&2; exit 2 ;;
esac

sv() { systemctl show "$1.service" -p "$2" --value 2>/dev/null || echo '?'; }
dropin() { echo "/etc/systemd/system/$1.service.d/60-hw-cgroup-delegate.conf"; }
cgdir() { local c; c=$(sv "$1" ControlGroup); if [ -n "$c" ] && [ "$c" != '?' ]; then echo "$CG$c"; fi; }
ours() { grep -qxF "$(dropin "$1")" "$CREATED" 2>/dev/null; }
# none | ours | foreign (файл есть, но метки нет)
file_state() {
  local f; f=$(dropin "$1")
  if [ ! -f "$f" ]; then echo none
  elif grep -qF "$MARK" "$f" 2>/dev/null; then echo ours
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
# раннер ещё в делегированной раскладке (подгруппа main)
delegated_live() { local d; d=$(cgdir "$1"); [ -n "$d" ] && [ -d "$d/main" ]; }
show() {
  local u
  for u in $UNITS; do
    printf '   %-30s в-списке=%s файл=%s Delegate=%s live-main=%s busy=%s\n' "$u" \
      "$(if ours "$u"; then echo yes; else echo no; fi)" "$(file_state "$u")" "$(sv "$u" Delegate)" \
      "$(if delegated_live "$u"; then echo yes; else echo no; fi)" "$(scan "$u")"
  done
}

echo "== сейчас:"; show
if [ ! -f "$CREATED" ]; then echo "== списка $CREATED нет: откатывать нечего."; exit 0; fi
if [ "$APPLY" = 0 ]; then
  echo "== сухой прогон. Будет удалено (только из списка и с меткой $MARK):"
  for u in $UNITS; do
    if ours "$u" && [ "$(file_state "$u")" = ours ]; then echo "   rm $(dropin "$u")"; fi
  done
  echo "== затем daemon-reload и restart только free: проверка по всем, пауза ${PAUSE} с, вторая проверка перед restart каждого."
  echo "== Применить: sudo hw-root-apply runner-cgroup-delegate-rollback --apply"
  exit 0
fi

L_OK=""; L_BUSY=""; L_UNK=""; L_FAIL=""; RC=0; TODO=""; CAND=""; RELOAD=0
for u in $UNITS; do
  ours "$u" || continue
  f=$(dropin "$u")
  if [ -L "$f" ] || [ -L "$(dirname "$f")" ] || { [ -e "$f" ] && [ ! -f "$f" ]; }; then
    echo "FAIL: $u: симлинк или не обычный файл на пути ($f), пропущен"; L_FAIL="$L_FAIL $u(симлинк)"; RC=1; continue
  fi
  case "$(file_state "$u")" in
    foreign) echo "чужой drop-in без метки, пропущен: $f"; L_FAIL="$L_FAIL $u(чужой-drop-in)"; RC=1; continue ;;
    ours)
      if rm -f "$f"; then rmdir "$(dirname "$f")" 2>/dev/null || true; RELOAD=1; echo "удалён: $f"
      else echo "FAIL: $u: rm"; L_FAIL="$L_FAIL $u(rm)"; RC=1; continue; fi ;;
    *) ;;
  esac
  TODO="$TODO $u"
done
if [ "$RELOAD" = 1 ] || [ -n "$TODO" ]; then
  if ! systemctl daemon-reload; then echo "FAIL: daemon-reload"; exit 1; fi
fi

note_skip() {
  case "$2" in
    busy) L_BUSY="$L_BUSY $1" ;;
    *) L_UNK="$L_UNK $1($2)"; echo "unknown: $1: ${2#unknown:}" ;;
  esac
}
for u in $TODO; do
  if ! delegated_live "$u"; then
    if [ "$(sv "$u" Delegate)" = no ]; then L_OK="$L_OK $u"; echo "OK: $u (уже без делегирования)"; continue; fi
  fi
  s=$(scan "$u")
  if [ "$s" = free ]; then CAND="$CAND $u"; else note_skip "$u" "$s"; fi
done
if [ -n "$CAND" ]; then sleep "$PAUSE"; fi
for u in $CAND; do
  s=$(scan "$u")   # вторая проверка — сразу перед restart этого юнита, между ними ничего нет
  if [ "$s" != free ]; then note_skip "$u" "$s"; continue; fi
  if ! systemctl restart "$u.service"; then echo "FAIL: $u: restart"; L_FAIL="$L_FAIL $u(restart)"; RC=1; continue; fi
  sleep 3
  if [ "$(sv "$u" Delegate)" = no ] && [ "$(systemctl is-active "$u.service" 2>/dev/null || true)" = active ] \
     && ! delegated_live "$u"; then
    echo "OK: $u"; L_OK="$L_OK $u"
  else
    echo "FAIL: $u: Delegate=$(sv "$u" Delegate) live-main=$(if delegated_live "$u"; then echo yes; else echo no; fi)"
    L_FAIL="$L_FAIL $u(проверка)"; RC=1
  fi
done

echo "== после:"; show
echo "== итог:"
echo "   OK:       ${L_OK:- -}"
echo "   занят (повтори --apply позже): ${L_BUSY:- -}"
echo "   unknown (повтори --apply позже): ${L_UNK:- -}"
echo "   FAIL:     ${L_FAIL:- -}"
exit $RC
