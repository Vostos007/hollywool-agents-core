#!/usr/bin/env bash
# Снимает запись группы ровно с двух файлов состояния плагинов Claude:
# Claude Code переписывает known_marketplaces.json и installed_plugins.json
# с umask запустившего процесса, у части лаунчеров он 0002. Условия те же,
# что у сужения в hw-update (_read_json_file): обычный файл владельца на
# первом уровне каталога, одна жёсткая ссылка, запись группы без записи
# остальных, группа файла — личная первичная группа без членов и без других
# пользователей с этой группой. Симлинки (find -type f их не считает
# обычными файлами), соседние файлы, файлы с несколькими ссылками и файлы с
# записью для остальных не трогаем: hw-update отклоняет их как возможно
# подменённые, и этот сигнал сторож скрывать не должен.
# Аргумент — каталог плагинов; по умолчанию личный ~/.claude/plugins.
set -euo pipefail

plugins="${1:-${HOME}/.claude/plugins}"
uid="$(id -u)"
gid="$(id -g)"
members="$(getent group "$gid" | cut -d: -f4)"
others="$(getent passwd | awk -F: -v g="$gid" -v u="$uid" '$4 == g && $3 != u {print $1}')"
if [ -n "$members" ] || [ -n "$others" ]; then
	echo "claude-plugins-mode: первичная группа $gid не личная — права не трогаю, решает hw-update" >&2
	exit 0
fi
find "$plugins" -maxdepth 1 -type f -user "$uid" -group "$gid" -links 1 \
	\( -name known_marketplaces.json -o -name installed_plugins.json \) \
	-perm -020 ! -perm /002 -exec /usr/bin/chmod g-w {} +
