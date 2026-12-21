#!/bin/bash
# bootstrap hollywool-agents: карта симлинков контура (Р3 плана 1c, контракт README):
# каталоги и файлы входа. Хуки Claude подключаются путями чекаута через
# install/register_hook, поэтому каталога hooks:$HOME/.claude/hooks в карте нет -
# ~/.claude/hooks остаётся живыми хуками машины (#680). Файлы инструкций из матрицы
# G.18 не входят в карту: install/sync пишет композиты или проверяет ссылки TruthSource.
# Двухфазно (P1 круга 4): сначала полная проверка карты без изменений, затем применение;
# чужой симлинк - REFUSE (перепривязка только с ADOPT_LINKS=1).
# Отказ: цель существует и не является нашей. После карты - sync и check.
set -euo pipefail

AGENTS_HOME="${AGENTS_HOME:-$HOME/.agents}"
MARKER="contour:own"
ADOPT_LINKS="${ADOPT_LINKS:-0}"
# Узкая установка: BOOTSTRAP_ONLY - список путей-источников карты через запятую или пробел
# (остальные записи не проверяются и не трогаются, ADOPT_LINKS действует только на выбранные);
# BOOTSTRAP_LINKS_ONLY=1 - только ссылки, без sync/check/wire_jev_route/register_hook.
# "Не задана" и "задана пустой" - разные вещи: только незаданная переменная означает "вся карта".
only_given=0
[ "${BOOTSTRAP_ONLY+x}" = "x" ] && only_given=1
BOOTSTRAP_ONLY="${BOOTSTRAP_ONLY:-}"
BOOTSTRAP_LINKS_ONLY="${BOOTSTRAP_LINKS_ONLY:-0}"

# карта: <путь в репозитории>:<цель-симлинк>. Каталоги (skills/, tools/, …) и файлы
# входа — файлы проверяются как файлы; каталог hooks/ не линкуется (см. шапку).
MAP=(
  "skills/own:$HOME/.claude/skills/own"
  "skills/own:${CODEX_HOME:-$HOME/.codex}/skills/own"
  "skills/own:$HOME/.gemini/config/skills/own"
  "skills/vendor:$HOME/.claude/skills/vendor"
  "skills/vendor:${CODEX_HOME:-$HOME/.codex}/skills/vendor"
  "skills/vendor:$HOME/.gemini/config/skills/vendor"
  "skills/own/horcachat:$HOME/.claude/skills/horcachat"
  "skills/own/horcachat:$HOME/.gemini/config/skills/horcachat"
  "skills/own/repo-split:$HOME/.claude/skills/repo-split"
  "skills/own/repo-split:$HOME/.gemini/config/skills/repo-split"
  "bin/hw-secrets:$HOME/.local/bin/hw-secrets"
  "bin/hw-update:$HOME/.local/bin/hw-update"
  "bin/hw-home:$HOME/.local/bin/hw-home"
  "bin/horcachat:$HOME/.local/bin/horcachat"
  "bin/hw-chat:$HOME/.local/bin/hw-chat"
  "bin/hw-ops:$HOME/.local/bin/hw-ops"
  "bin/hw-permit:$HOME/.local/bin/hw-permit"
  "bin/gh-ledger:$HOME/.local/bin/gh-ledger"
  "bin/hw-review:$HOME/.local/bin/hw-review"
  "bin/hw-m1:$HOME/.local/bin/hw-m1"
  "bin/hw-merge:$HOME/.local/bin/hw-merge"
  "bin/hw-board:$HOME/.local/bin/hw-board"
  "bin/hw-ci:$HOME/.local/bin/hw-ci"
  "tools/claude-plugins:$HOME/.agents/claude-plugins"
  "tools/agy-plugins:$HOME/.agents/agy-plugins"
  "tools/codex-plugins:$HOME/.agents/codex-plugins"
  "tools/shims/infisical-hw-run:$HOME/.local/bin/infisical-hw-run"
  "orchestration/jev/pi_jev.ts:$HOME/.pi/agent/extensions/hollywool-jev.ts"
  "orchestration/jev/opencode_jev.ts:$HOME/.config/opencode/plugin/hollywool-jev.ts"
  "orchestration/jev/hermes_jev:$HOME/.hermes/plugins/hollywool-jev"
  "hooks/no_hidden_agents.py:$HOME/.agents/hooks/no_hidden_agents.py"
  "hooks/deny-dangerous.sh:$HOME/.agents/hooks/deny-dangerous.sh"
  "hooks/dangerous-patterns.txt:$HOME/.agents/hooks/dangerous-patterns.txt"
  ".:$HOME/.config/hollywool-agents/home"
)

# Все ссылки контура ведут в ОДНО дерево - то, из которого запущен bootstrap (BL-6a556729).
# Исполняющая копия обновляется командой install/update_exec_copy.sh.
# запись "." — сам этот чекаут: bootstrap, запущенный из исполняющей копии,
# ставит ссылку-дом агентов на неё (наряд jev-one-source).

# Список разбирается read -ra: он делит по запятой и пробелу и НЕ раскрывает шаблоны файлов
# (незакавыченная подстановка превратила бы "hook?" в имя каталога hooks из текущего каталога).
# Ошибка закрывает запуск: заданный, но пустой или кривой выбор никогда не превращается в "всё".
only_items=()
if [ "$only_given" -eq 1 ]; then
  case "$BOOTSTRAP_ONLY" in
    *$'\n'*|*$'\r'*|*$'\t'*)
      echo "bootstrap: BOOTSTRAP_ONLY не должен содержать перевод строки, возврат каретки или табуляцию; изменений не сделано" >&2
      exit 1 ;;
  esac
  IFS=', ' read -ra only_items <<< "$BOOTSTRAP_ONLY" || true
  if [ "${#only_items[@]}" -eq 0 ]; then
    echo "bootstrap: BOOTSTRAP_ONLY задан, но в нём нет ни одного имени записи; изменений не сделано (для всей карты не задавайте переменную)" >&2
    exit 1
  fi
fi
selected() {  # запись в выборе, если BOOTSTRAP_ONLY не задан или перечисляет её источник
  [ "$only_given" -eq 0 ] && return 0
  local item
  for item in "${only_items[@]}"; do [ "$item" = "$1" ] && return 0; done
  return 1
}
for item in ${only_items[@]+"${only_items[@]}"}; do
  known=0
  for entry in "${MAP[@]}"; do [ "${entry%%:*}" = "$item" ] && known=1; done
  if [ "$known" -eq 0 ]; then
    echo "bootstrap: BOOTSTRAP_ONLY называет запись, которой нет в карте: $item; изменений не сделано" >&2
    exit 1
  fi
done

# Единственное сравнение «цель уже готова» (ревью #441, круг 4: одна функция, один смысл).
# Истина ⇔ realpath -e обеих сторон успешен и строки равны: -e разворачивает симлинки
# файла и каталогов (HOME через ссылку, иное написание того же пути) и ОТНОСИТЕЛЬНУЮ
# цель ссылки — от каталога ссылки, не от cwd; висячая ссылка даёт отказ realpath → ложь;
# жёсткая ссылка даёт разные realpath → ложь. -m запрещён: он молчит на висячих и
# разворачивает от cwd.
resolved_same() {
  local a b
  # отказ realpath -e и есть «не готово»: его текст в stderr не нужен (ревью #441, круг 5)
  a="$(realpath -e -- "$1" 2>/dev/null)" || return 1
  b="$(realpath -e -- "$2" 2>/dev/null)" || return 1
  [ "$a" = "$b" ]
}

# фаза 1: проверка всей карты, ноль изменений
status=0
plan=()
for entry in "${MAP[@]}"; do
  src_rel="${entry%%:*}"
  dst="${entry#*:}"
  selected "$src_rel" || continue
  src="$AGENTS_HOME/$src_rel"
  if [ "$src_rel" = "." ]; then src="$AGENTS_HOME"; fi
  if [ ! -e "$src" ]; then
    if [ "$only_given" -eq 1 ]; then
      echo "bootstrap: BOOTSTRAP_ONLY назвал $src_rel, но в репозитории нет $src; изменений не сделано" >&2
      status=1
    else
      echo "SKIP: в репозитории нет $src"
    fi
    continue
  fi
  # «Уже готово» — только resolved_same (realpath -e обеих сторон): симлинк на источник
  # в любом написании или цель, совпадающая с источником по realpath. Жёсткая ссылка,
  # обычный файл, висячая и чужая ссылки «уже готовым» не считаются.
  if resolved_same "$dst" "$src"; then
    if [ -L "$dst" ]; then
      plan+=("OK $dst")
    else
      plan+=("OK $dst (цель и есть источник)")  # AGENTS_HOME=~/.agents: файл уже на месте, ссылка не нужна
    fi
  elif [ -L "$dst" ]; then
    current="$(readlink "$dst")"
    if [ "$ADOPT_LINKS" = "1" ]; then
      plan+=("REPOINT $dst|$current|$src")
    else
      echo "REFUSE: $dst - симлинк на чужой путь ($current); перепривязка: ADOPT_LINKS=1 (прежняя цель будет записана)" >&2
      status=1
    fi
  elif [ -f "$dst" ] && head -c 512 "$dst" | /usr/bin/grep -q "$MARKER"; then
    plan+=("REPLACE_OWNED_FILE $dst|$src")
  elif [ -e "$dst" ]; then
    echo "REFUSE: $dst существует и не наш (не симлинк в этот чекаут и не файл с маркером $MARKER);" >&2
    echo "        перенеси содержимое в $src или убери цель руками; молча затирать нельзя" >&2
    status=1
  else
    plan+=("LINK $dst|$src")
  fi
done

if [ "$status" -ne 0 ]; then
  echo "bootstrap: карта не сошлась, изменений не сделано, sync/check не запускались" >&2
  exit 1
fi

# остатки оборванных прошлых запусков: временные ссылки замены нашего же шаблона имени
for entry in "${MAP[@]}"; do
  selected "${entry%%:*}" || continue
  for stale in "${entry#*:}".bootstrap-new.*; do
    [ -L "$stale" ] && rm -f "$stale"
  done
done

# фаза 2: применение проверенного плана с компенсацией (Sol-P1 перепроверки 3:
# сбой поздней ссылки/sync/check откатывает РАННИЕ применённые изменения - смеси нет)
applied=()
owned_backups=()
created_dirs=()
cleanup_owned_backups() {
  local dir
  for dir in "${owned_backups[@]+"${owned_backups[@]}"}"; do
    rm -f -- "$dir/original"
    rmdir -- "$dir"
  done
}
# Sol-P1 (перепроверка 6): побайтовый откат - созданные родительские каталоги и lock-файл
# state, которых не было до запуска, тоже убираются
[ -e "$AGENTS_HOME/.contour-state.json.lock" ] && lock_was_present=1 || lock_was_present=0
make_parent() {
  local parent="$1" probe="$1"
  local missing=()
  while [ ! -e "$probe" ]; do
    missing+=("$probe"); probe="$(dirname "$probe")"
  done
  mkdir -p "$parent" || return 1
  created_dirs+=("${missing[@]+"${missing[@]}"}")  # bash 3.2 + set -u: пустой массив
}
# Замена ссылки без окна «ссылки нет»: новая под временным именем в том же каталоге и rename
# поверх старой (os.replace атомарен и не идёт по ссылке-каталогу). Сбой оставляет старую ссылку.
# Создание и замена - в ОДНОМ python3: SIGTERM/SIGHUP превращаются в исключение, а finally
# убирает временное имя, так что обрыв между созданием и заменой не оставляет мусора.
# BOOTSTRAP_TEST_HOLD — только с BOOTSTRAP_ALLOW_TEST_HOLD=1 и путём внутри TMPDIR.
replace_link() {
  local target="$1" dst="$2" tmp="$2.bootstrap-new.$$"
  python3 -c '
import os, signal, sys, tempfile, time
target, tmp, dst = sys.argv[1:4]
def stop(signum, frame):
    raise SystemExit(128 + signum)
for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, stop)
try:
    if os.path.islink(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    hold = os.environ.get("BOOTSTRAP_TEST_HOLD")
    if hold and os.environ.get("BOOTSTRAP_ALLOW_TEST_HOLD") == "1":
        base = os.path.realpath(os.environ.get("TMPDIR") or tempfile.gettempdir())
        hold_real = os.path.realpath(os.path.dirname(hold) or ".")
        if hold_real == base or hold_real.startswith(base + os.sep):
            open(hold, "w").close()
            time.sleep(30)
    os.replace(tmp, dst)
finally:
    if os.path.islink(tmp):
        os.unlink(tmp)
' "$target" "$tmp" "$dst"
}
rollback_links() {
  echo "bootstrap: сбой в фазе применения - откат ${#applied[@]} применённых ссылок" >&2
  for entry in "${applied[@]}"; do
    dst="${entry%%|*}"; rest="${entry#*|}"; kind="${rest%%|*}"; old="${rest#*|}"
    if [ "$kind" = F ]; then
      backup="${old%%|*}"; target="${old#*|}"
      if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$target" ]; then
        mv -fT -- "$backup/original" "$dst" || echo "ROLLBACK: копия осталась в $backup/original" >&2
      elif [ ! -L "$dst" ] && [ -f "$dst" ] && cmp -s -- "$dst" "$backup/original"; then
        rm -f -- "$backup/original"  # замена не состоялась
      else
        echo "ROLLBACK: $dst изменён; копия осталась в $backup/original" >&2
      fi
      rmdir -- "$backup" 2>/dev/null || true
    elif [ "$kind" = L ]; then
      target="${old#*|}"; old="${old%%|*}"
      if [ "$(readlink "$dst" 2>/dev/null)" = "$old" ]; then continue; fi  # замена не состоялась
      if [ ! -L "$dst" ] || [ "$(readlink "$dst" 2>/dev/null)" != "$target" ]; then
        echo "ROLLBACK: $dst изменён; чужая замена сохранена" >&2
        continue
      fi
      if replace_link "$old" "$dst"; then
        echo "ROLLBACK: $dst -> $old (прежняя цель возвращена)" >&2
      else
        echo "ROLLBACK: не удалось вернуть $dst -> $old" >&2
      fi
    else
      if [ -L "$dst" ] && [ "$(readlink "$dst" 2>/dev/null)" = "$old" ]; then
        rm -f "$dst"
        echo "ROLLBACK: $dst удалена (была создана)" >&2
      fi
    fi
  done
  for d in "${created_dirs[@]+"${created_dirs[@]}"}"; do
    rmdir "$d" 2>/dev/null && echo "ROLLBACK: каталог $d удалён (был создан)" >&2
  done
  [ "$lock_was_present" -eq 0 ] && rm -f "$AGENTS_HOME/.contour-state.json.lock"
  exit 1
}

for step in "${plan[@]}"; do
  action="${step%% *}"
  args="${step#* }"
  case "$action" in
    OK) echo "OK (уже): $args" ;;
    LINK)
      dst="${args%%|*}"; src="${args#*|}"
      make_parent "$(dirname "$dst")" || rollback_links
      ln -s "$src" "$dst" || rollback_links
      applied+=("$dst|N|$src")
      echo "LINK: $dst -> $src" ;;
    REPOINT)
      rest="${args#*|}"; dst="${args%%|*}"; old="${rest%%|*}"; src="${rest#*|}"
      applied+=("$dst|L|$old|$src")  # до журнала и замены: сбой записи журнала тоже откатывает
      echo "$(date -u +%Y%m%dT%H%M%SZ) $dst -> $old" >> "$AGENTS_HOME/.bootstrap-repoint.log" || rollback_links
      replace_link "$src" "$dst" || rollback_links
      echo "REPOINT: $dst -> $src (прежняя: $old в журнале)" ;;
    REPLACE_OWNED_FILE)
      dst="${args%%|*}"; src="${args#*|}"
      make_parent "$(dirname "$dst")" || rollback_links
      backup_base="$dst"
      # Skill loaders must not see recovery copies, even if bootstrap is interrupted.
      case "$dst" in
        */skills/own|*/skills/vendor) backup_base="${dst%/skills/*}/.${dst##*/}" ;;
      esac
      backup="$(mktemp -d "${backup_base}.bootstrap-backup.XXXXXXXX")" || rollback_links
      if ! cp -p -- "$dst" "$backup/original"; then
        rm -f -- "$backup/original"
        rmdir -- "$backup" 2>/dev/null || true
        rollback_links
      fi
      owned_backups+=("$backup")
      applied+=("$dst|F|$backup|$src")
      replace_link "$src" "$dst" || rollback_links
      echo "LINK (файл с маркером заменён): $dst -> $src" ;;
  esac
done

if [ "$BOOTSTRAP_LINKS_ONLY" = "1" ]; then
  cleanup_owned_backups
  echo "bootstrap: BOOTSTRAP_LINKS_ONLY=1 - ссылки применены, sync/check/wire_jev_route/register_hook не запускались"
  exit 0
fi

echo "== install/sync (без --adopt; при отказах первой установки повтори с --adopt) =="
transaction_dir="$(mktemp -d "$AGENTS_HOME/.bootstrap-transaction.XXXXXX")" || rollback_links  # P2 (Opus): окно set -e
sync_report="$transaction_dir/sync.json"
check_report="$transaction_dir/check.json"

snapshot_file() {
  local source="$1" name="$2"
  if [ -e "$source" ]; then
    cp "$source" "$transaction_dir/$name" || return 1
    : > "$transaction_dir/$name.present" || return 1
  fi
}

restore_file() {
  local target="$1" name="$2"
  if [ -e "$transaction_dir/$name.present" ]; then
    cp "$transaction_dir/$name" "$target"
  else
    rm -f "$target"
  fi
}

snapshot_file "$AGENTS_HOME/.contour-state.json" state || rollback_links
snapshot_file "$AGENTS_HOME/.contour-instructions.json" interchange || rollback_links

rollback_synced_targets() {
  python3 - "$AGENTS_HOME" "$AGENTS_HOME/install/sync" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

root, sync_path = map(Path, sys.argv[1:])
state_path = root / ".contour-state.json"
if not state_path.exists():
    raise SystemExit(0)
try:
    state = json.loads(state_path.read_text())
except (OSError, json.JSONDecodeError) as error:
    print(f"bootstrap: durable state is not valid JSON: {error}", file=sys.stderr)
    raise SystemExit(1)

records = state.get("last_generated")
if not isinstance(records, dict):
    print("bootstrap: durable state has no last_generated map", file=sys.stderr)
    raise SystemExit(1)

sys.path.insert(0, str(root / "install"))
from instructions import _opencode_uses_truthsource, _target_path, detect

home = Path.home()
for row in detect(home):
    if _opencode_uses_truthsource(row, root):
        continue  # sync не писал инструкции OpenCode; старый probe откатывается явно
    if str(_target_path(row, home)) in records:
        result = subprocess.run([str(sync_path), "--restore", "--harness", row.harness])
        if result.returncode:
            print(f"bootstrap: restore failed for {row.harness}: rc={result.returncode}", file=sys.stderr)
            raise SystemExit(result.returncode)
PY
}

rollback() {
  local cause="$1"
  if ! rollback_synced_targets; then
    echo "bootstrap: $cause rollback could not restore synced targets" >&2
  fi
  if ! restore_file "$AGENTS_HOME/.contour-state.json" state || ! restore_file "$AGENTS_HOME/.contour-instructions.json" interchange; then
    echo "bootstrap: $cause rollback could not restore metadata" >&2
  fi
  rm -rf "$transaction_dir"
  rollback_links
}

sync_status=0
"$AGENTS_HOME/install/sync" "$@" > "$sync_report" 2>&1 || sync_status=$?
if [ "$sync_status" -ne 0 ]; then
  cat "$sync_report"
  echo "bootstrap: sync отказал - откат применённых целей и ссылок (Sol-P4)" >&2
  rollback sync
fi

echo "== install/check (первичная установка: непробенные строки не красят; строгий режим - CI/launchd) =="
check_status=0
"$AGENTS_HOME/install/check" --allow-unverified > "$check_report" || check_status=$?
cat "$check_report" || rollback check
if [ "$check_status" -ne 0 ]; then
  echo "bootstrap: check отказал после применения карты" >&2
  rollback check
fi
rm -rf "$transaction_dir"
cleanup_owned_backups

# Маршрут скиллов Jev (J4) — одна запись UserPromptSubmit во все CLI (Claude, Codex, grok).
echo "== install/wire_jev_route (хук маршрута скиллов Jev во все CLI) =="
python3 "$AGENTS_HOME/install/wire_jev_route.py" \
  || echo "bootstrap: wire_jev_route не смог записать хук - предупреждение, не отказ" >&2

# Глобальная защита (unit 4): InstructionsLoaded + сторож запуска агентов в настройках
# Claude и Codex, путями в ЭТОТ чекаут; устаревший путь на другой чекаут
# обновляется, чужие записи не трогаются, повтор идемпотентен. Проекты без
# собственных локальных хуков получают защиту отсюда.
echo "== install/register_hook (глобальная защита: сторожа в настройках) =="
python3 "$AGENTS_HOME/install/register_hook.py" --install-git-hook \
  || echo "bootstrap: register_hook не смог записать хуки - предупреждение, не отказ" >&2

# База инструментов кода (serena, graphify, gbrain) во все клиенты hw-run родными
# командами `<cli> mcp add/list` из одного шаблона. Только добавляет отсутствующие серверы,
# существующие не трогает. Сбой — предупреждение, не отказ bootstrap.
echo "== install/install_mcp_base (MCP-база: добавить отсутствующие серверы) =="
python3 "$AGENTS_HOME/install/install_mcp_base.py" --apply \
  || echo "bootstrap: install_mcp_base отказал или нашёл расхождение - предупреждение, не отказ" >&2
