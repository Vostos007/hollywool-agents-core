#!/bin/sh
# Хук своих раннеров (ACTIONS_RUNNER_HOOK_JOB_STARTED в .env раннера) — защита
# СВОИХ раннеров. Workflow ветка приносит сама, поэтому правило hh/* в YAML —
# маршрутизация, не защита; эта строка вне кода ветки, ветка её не меняет.
# Исполняется раннером ДО любого шага задания. Правила (первое совпадение):
#   1. ветки бота H/H — GITHUB_HEAD_REF начинается с hh/ или
#      GITHUB_REF = refs/heads/hh/* — отказ;
#   2. pull_request/pull_request_target: GITHUB_EVENT_PATH читается
#      /usr/bin/python3 -I; отказ, если pull_request.head.repo.fork не строго
#      false, если pull_request.head.ref начинается с hh/ или если событие
#      не прочитано (fail closed);
#   3. остальное разрешено: своя ветка push, push main/develop, dispatch.
# При отказе читается цепочка от родителя до init. SIGKILL получает ТОЛЬКО
# предок, чей comm прочитан и равен ровно Runner.Worker; слепой kill по
# $PPID запрещён: ошибка чтения comm или status на любом уровне означает,
# что подтверждённого Worker нет, и сигнал никому не отправляется — наугад
# убитый процесс мог оказаться чужим Runner.Worker (например, CI-работы,
# в дереве которой исполняются тесты самого хука). Отказ задания (exit 1)
# остаётся безусловным.
# При живом Worker после сигнала повтор возможен только при том же comm;
# состояние D и переиспользование PID ограничивают надёжность проверки.
# Значения окружения не исполняются и не подставляются в eval: печать только
# через printf '%s'. Ставится на раннеры трёх репозиториев: hollywool-agents
# (push, pull_request), Hollywool-Loyalty (push и pull_request в main/develop,
# workflow_dispatch), hollywool-ru (push main, pull_request, workflow_dispatch)
# — свои ветки и push в develop проходят. Решение владельца 23.11.2026.
# Откат: убрать строку ACTIONS_RUNNER_HOOK_JOB_STARTED из .env раннера и
# перезапустить его службу.
set -u

# Единственная точка, где живёт путь /proc: константа кода хука, не окружения
# (ветка могла бы подставить свой «/proc» через env — не даём). Тест недоступного
# /proc подменяет именно эту строку.
proc_root="/proc"

# Подъём от родителя по /proc до init; найденный Worker получает SIGKILL.
# Переключателей для тестов нет: проверяется реальное дерево процессов.
# Сигнал — только предку с проверенным comm == Runner.Worker; слепой
# kill $PPID при ошибке чтения /proc исключён (код возврата 2 — Worker
# не подтверждён; deny всё равно выходит 1).
kill_worker() {
  pid=$PPID
  chain=""
  levels=0
  while :; do
    levels=$((levels + 1))
    if ! comm=$(cat "$proc_root/$pid/comm" 2>/dev/null) || [ -z "$comm" ]; then
      printf '%s\n' "runner-guard: чтение /proc не удалось на уровне $levels — Worker не подтверждён, никого не убиваю (fail closed без сигнала)" >&2 || true
      return 2
    fi
    if [ -z "$chain" ]; then chain="$comm"; else chain="$chain -> $comm"; fi
    if [ "$comm" = "Runner.Worker" ]; then
      printf '%s\n' "runner-guard: цепочка предков: $chain" >&2 || true
      kill -KILL "$pid" 2>/dev/null || true
      # Проверка смерти Worker'а: зомби или пропавшая запись /proc — норма
      # (родитель ещё не забрал). Живой после паузы — повторный SIGKILL
      # только если comm всё ещё Runner.Worker (тот же номер мог достаться
      # чужому процессу — переиспользование PID), затем громкое
      # предупреждение об остаточном риске: процесс тем же uid не переживает
      # SIGKILL вне состояния D, но стопроцентной гарантии нет — шаги задания
      # могут исполниться.
      state=""
      for _ in 1 2; do
        sleep 0.05 2>/dev/null || true
        state=$(sed -n 's/^.*) \([A-Za-z]\) .*$/\1/p' "$proc_root/$pid/stat" 2>/dev/null || true)
        case "$state" in
          Z) state="" ; break ;;
        esac
        [ -d "$proc_root/$pid" ] || { state="" ; break ; }
      done
      if [ -n "$state" ]; then
        comm_after=$(cat "$proc_root/$pid/comm" 2>/dev/null || true)
        if [ "$comm_after" = "Runner.Worker" ]; then
          kill -KILL "$pid" 2>/dev/null || true
        fi
        printf '%s\n' "runner-guard: Worker $pid пережил kill -KILL (состояние $state) — остаточный риск, шаги задания могут исполниться" >&2 || true
      fi
      return 0
    fi
    if ! ppid=$(sed -n 's/^PPid:[[:space:]]*//p' "$proc_root/$pid/status" 2>/dev/null); then ppid=""; fi
    case "$ppid" in
      ''|*[!0-9]*)
        printf '%s\n' "runner-guard: чтение /proc не удалось на уровне $levels — Worker не подтверждён, никого не убиваю (fail closed без сигнала)" >&2 || true
        return 2 ;;
      0|1) break ;;
    esac
    pid="$ppid"
  done
  printf '%s\n' "runner-guard: Runner.Worker не найден (цепочка предков: $chain) — процесс не исполняется раннером, никого не убиваю" >&2 || true
  return 1
}

deny() {
  printf '%s\n' "runner-guard: отказ — $1" >&2 || true
  # kill_worker может вернуть 1 (Worker не найден) или 2 (/proc не читается):
  # под bash -e (set -e) простой вызов с ненулевым кодом оборвал бы deny до
  # exit 1 — код отказа обязан оставаться ровно 1, поэтому глотаем код.
  kill_worker || true
  exit 1
}

# 1. Ветки бота H/H: код исполнителя, на своём раннере не исполняется.
case "${GITHUB_HEAD_REF:-}" in
  hh/*) deny "ветка ${GITHUB_HEAD_REF:-} бота H/H не исполняется на своём раннере (только облако)" ;;
esac
case "${GITHUB_REF:-}" in
  refs/heads/hh/*) deny "push ветки ${GITHUB_REF:-} бота H/H не исполняется на своём раннере (только облако)" ;;
esac

# 2. Событие разбирается для ЛЮБОГО GITHUB_EVENT_NAME (возврат Codex, круг 2):
#    payload событий pull_request_review и pull_request_review_comment тоже
#    несёт pull_request, у workflow_run чужая ветка/репозиторий под другими
#    именами. Payload не прочитан или не JSON-объект — отказ (fail closed);
#    есть объект pull_request — head.repo.fork строго false и head.ref не hh/;
#    есть объект workflow_run — head_branch не hh/ и head_repository.fork
#    строго false.
verdict=$(/usr/bin/python3 -I -c '
import json, sys
verdict = "unreadable"
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        ev = json.load(fh)
    if isinstance(ev, dict):
        pr = ev.get("pull_request")
        wr = ev.get("workflow_run")
        if isinstance(pr, dict):
            head = pr.get("head") or {}
            repo = head.get("repo") or {}
            if repo.get("fork") is not False:
                verdict = "fork"
            elif str(head.get("ref") or "").startswith("hh/"):
                verdict = "hh"
            else:
                verdict = "own"
        elif isinstance(wr, dict):
            if str(wr.get("head_branch") or "").startswith("hh/"):
                verdict = "hh"
            elif (wr.get("head_repository") or {}).get("fork") is not False:
                verdict = "fork"
            else:
                verdict = "own"
        else:
            verdict = "own"
except Exception:
    verdict = "unreadable"
print(verdict)
sys.exit(0 if verdict != "unreadable" else 3)' "${GITHUB_EVENT_PATH:-/nonexistent}" 2>/dev/null) || verdict="unreadable"
case "$verdict" in
  own) : ;;
  fork) deny "форк (pull_request или workflow_run) не исполняется на своём раннере (только облако)" ;;
  hh) deny "ветка hh/ (head.ref или workflow_run.head_branch) не исполняется на своём раннере (только облако)" ;;
  *) deny "событие ${GITHUB_EVENT_NAME:-} не прочитано (fail closed, только облако)" ;;
esac

# 3. Остальное разрешено: payload без pull_request/workflow_run — своя ветка
#    push, push main/develop, workflow_dispatch.
exit 0
