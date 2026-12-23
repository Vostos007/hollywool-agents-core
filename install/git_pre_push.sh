#!/bin/sh
set -eu
# Git exports repository-specific variables to hooks; do not leak them to snapshots.
for var in $(git rev-parse --local-env-vars); do unset "$var"; done
root=$(git rev-parse --show-toplevel) || exit 1
cd "$root"
tmp=''
wt=''
# Удаляет временный worktree (если был) и каталог снимка; 1 — запись worktree не снялась.
cleanup() {
    status=0
    # Только адресное удаление: общий prune мог бы снять записи чужих worktree.
    # remove снимает запись и тогда, когда каталог уже удалён; при отказе решает регистрация.
    if [ -n "$wt" ]; then
        if git worktree remove --force "$wt" </dev/null 2>/dev/null; then
            wt=''
        elif list=$(git worktree list --porcelain </dev/null) \
                && ! printf '%s\n' "$list" | grep -qxF "worktree $wt"; then
            wt=''  # не был зарегистрирован (add не прошёл)
        else
            echo "pre-push: не удалось убрать временный worktree $wt" >&2
            status=1
        fi
    fi
    if [ -n "$tmp" ] && [ "$status" = 0 ]; then
        if rm -rf -- "$tmp"; then
            tmp=''
        else
            echo "pre-push: не удалось удалить временный каталог $tmp" >&2
            status=1
        fi
    fi
    return "$status"
}
trap 'cleanup || :' EXIT
# Сигнал прерывает хук с ошибкой: push не продолжается после частичной проверки.
trap 'exit 1' HUP INT TERM

while read -r local_ref local_sha remote_ref remote_sha; do
    case "$local_sha" in
        *[!0]*) ;;
        *) echo "pre-push: удаление $remote_ref пропущено"; continue ;;
    esac
    if ! git cat-file -e "$local_sha^{commit}" 2>/dev/null; then
        echo "pre-push: $local_ref не указывает на коммит, пропущено"
        continue
    fi
    if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))'; then
        echo 'pre-push: нужен python3 версии 3.13 или новее, отправка отменена' >&2
        exit 1
    fi
    tmp=$(mktemp -d "${TMPDIR:-/tmp}/pre-push.XXXXXXXX") || exit 1
    # Абсолютный путь без ссылок: так его печатает git worktree list (сверка в cleanup).
    tmp=$(cd "$tmp" && pwd -P) || exit 1
    mkdir "$tmp/tree"
    if ! python3 - "$local_sha" "$tmp/tree" <<'PY'
import os
import subprocess
import sys

try:
    sha, root = sys.argv[1], os.fsencode(sys.argv[2])
    tree = subprocess.run(['git', 'ls-tree', '-r', '-z', sha], check=True,
                          stdout=subprocess.PIPE, stdin=subprocess.DEVNULL).stdout
    entries = []
    for item in tree.split(b'\0'):
        if not item:
            continue
        metadata, path = item.split(b'\t', 1)
        mode, kind, oid = metadata.split()
        if path.startswith(b'/') or b'..' in path.split(b'/'):
            raise ValueError(f'небезопасный путь: {os.fsdecode(path)!r}')
        if mode == b'160000':
            continue
        if mode not in (b'100644', b'100755', b'120000') or kind != b'blob':
            raise ValueError(f'неподдерживаемый объект: {os.fsdecode(path)!r}')
        entries.append((mode, oid, path))
    result = subprocess.run(['git', 'cat-file', '--batch'], check=True,
                            input=b''.join(oid + b'\n' for _, oid, _ in entries),
                            stdout=subprocess.PIPE).stdout
    pos = 0
    for mode, oid, path in entries:
        end = result.index(b'\n', pos)
        actual, kind, size = result[pos:end].split()
        if actual != oid or kind != b'blob':
            raise ValueError('неверный ответ git cat-file')
        size = int(size)
        data = result[end + 1:end + 1 + size]
        if len(data) != size or result[end + 1 + size:end + 2 + size] != b'\n':
            raise ValueError('неполный ответ git cat-file')
        pos = end + 2 + size
        target = os.path.join(root, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if mode == b'120000':
            os.symlink(data, target)
        else:
            with open(target, 'xb') as f:
                f.write(data)
            os.chmod(target, int(mode, 8) & 0o777)
except (OSError, ValueError, subprocess.CalledProcessError) as exc:
    print(f'pre-push: ошибка создания снимка: {exc}', file=sys.stderr)
    sys.exit(1)
PY
    then
        exit 1
    fi
    for check in \
        .github/checks/compiles.py \
        .github/checks/composite_limits.py \
        .github/checks/no_secrets.py \
        .github/checks/no_absolute_paths.py \
        .github/checks/skill_length.py \
        .github/checks/manifest_sha.py
    do
        if ! (cd "$tmp/tree" && python3 "$check" </dev/null); then
            echo "pre-push: ошибка проверки $check для $local_ref, отправка отменена" >&2
            exit 1
        fi
    done
    split_guard=.github/checks/split_drift_guard.py
    if [ -f "$tmp/tree/$split_guard" ] && [ ! -f "$tmp/tree/PUBLIC_SNAPSHOT" ]; then
        if ! (cd "$tmp/tree" && python3 "$split_guard" --repo "$tmp/tree" --git-repo "$root" --rev "$local_sha" </dev/null); then
            echo "pre-push: ошибка проверки $split_guard для $local_ref, отправка отменена" >&2
            exit 1
        fi
    fi
    # Тесты идут один раз: закрытые — в CI репозитория, открытые — в public-ci, без них слияния
    # нет. Здесь они нужны только веткам hh/*, где CI не запускается вовсе (ci.yml).
    # Быстрый набор тестов hh/*: на точном отправляемом коммите во
    # временном отдельном worktree (не рабочая копия), с временным HOME, без stdin хука.
    fast=.github/checks/run_fast_tests.py
    if [ "${HW_PREPUSH_FAST:-1}" = 0 ]; then
        echo "pre-push: быстрые тесты выключены (HW_PREPUSH_FAST=0), пропущено"
    elif [ "${remote_ref#refs/heads/[hH][hH]/}" = "$remote_ref" ]; then  # startsWith в Actions не различает регистр
        echo "pre-push: тесты $remote_ref запустит CI, здесь не повторяются"
    elif [ ! -f "$tmp/tree/$fast" ]; then
        echo "pre-push: в $local_ref нет $fast, быстрые тесты пропущены"
    elif ! base=$(git rev-parse --verify -q 'refs/remotes/origin/main^{commit}'); then
        echo "pre-push: нет origin/main, быстрые тесты пропущены"
    else
        wt="$tmp/wt"
        if ! git worktree add -q --detach "$wt" "$local_sha" </dev/null; then
            echo "pre-push: не удалось создать временный worktree, отправка отменена" >&2
            exit 1
        fi
        mkdir "$tmp/home"
        # pytest может стоять в пользовательских пакетах: их путь фиксируется до подмены HOME.
        userbase=$(python3 -c 'import site; print(site.getuserbase())' </dev/null)
        echo "pre-push: быстрые тесты для $local_ref (выключить: HW_PREPUSH_FAST=0)"
        # Чистое окружение, как у раннера CI: унаследованные PYTEST_ADDOPTS, PYTHONPATH,
        # HW_* и прочие переменные сессии не меняют состав и исход прогона.
        if (cd "$wt" && env -i PATH="$PATH" HOME="$tmp/home" LANG=C.UTF-8 \
                TMPDIR="${TMPDIR:-/tmp}" PYTHONUSERBASE="$userbase" \
                python3 "$fast" --base "$base" </dev/null); then
            rc=0
        else
            rc=$?
        fi
        if ! cleanup; then
            exit 1
        fi
        if [ "$rc" != 0 ]; then
            echo "pre-push: быстрые тесты упали для $local_ref (код $rc), отправка отменена" >&2
            exit 1
        fi
    fi
    cleanup
done
