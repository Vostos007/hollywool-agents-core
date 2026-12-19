#!/usr/bin/env bash
# repo-split PR guard: a private PR changes either the public prefix or private files, never both,
# in total and in every single commit, so a commit message about private work never becomes public.
#
#   guard-pr.sh <base> <head>     prints public=true|false; exit 1 when the PR mixes both sides
#
# Reads PREFIX and SCHEME from REPO_SPLIT_CONF (default .github/repo-split.conf), like export.sh.
set -euo pipefail
export LC_ALL=C

CONF=${REPO_SPLIT_CONF:-.github/repo-split.conf}
die() { printf '::error::%s\n' "$*" >&2; exit 1; }
[ -f "$CONF" ] || die "missing $CONF"
base=${1:?base} head=${2:?head}
# Корневой PUBLIC_SNAPSHOT (любой тип, включая симлинк) не входит ни в один PR: по правилу
# стороны (install/manifest_io.py) он объявил бы дерево открытой копией, а доверенная
# проверка hw-merge всегда идёт с HW_SPLIT_SIDE=private. Проверка до раннего exit 0 для
# SCHEME=snapshot: схема публикации сообщений не отменяет правило стороны.
marker=$(git ls-tree "$head" -- PUBLIC_SNAPSHOT) || die "git ls-tree $head failed"
[ -z "$marker" ] || die "PR adds a root PUBLIC_SNAPSHOT ($head) - the open-copy marker never enters the closed repo; the side rule reads it from HW_SPLIT_SIDE, not from the tree"
# SCHEME=snapshot publishes one bot commit with a fixed message, never the PR's commits, so a
# PR may change both sides; the public preview always runs (export.sh decides what is public).
if [ "$(sed -n 's/^SCHEME=//p' "$CONF" | tail -n 1)" = snapshot ]; then
  echo "snapshot scheme: commit messages are not published, no split needed" >&2
  echo "public=true"
  exit 0
fi
PREFIX=$(sed -n 's/^PREFIX=//p' "$CONF" | tail -n 1)
[[ $PREFIX =~ ^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$ ]] || die "PREFIX in $CONF must be a relative directory"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

# side <file>: counts NUL-separated names under the prefix and outside it. --no-renames lists
# both sides of a move; -z keeps names raw and whole: a directory named "<newline>app" stays one
# private name instead of splitting into an empty line and a public-looking "app/...".
side() {
  local pub=0 priv=0 line
  while IFS= read -r -d '' line; do
    if [[ $line == "$PREFIX"/* ]]; then pub=$((pub + 1)); else priv=$((priv + 1)); fi
  done < "$1"
  echo "$pub $priv"
}

# Whole PR: diff from the merge base of base and head (what the PR adds).
mb=$(git merge-base "$base" "$head")
git diff --no-renames --name-only -z "$mb" "$head" > "$tmp/all"
counts=$(side "$tmp/all")
[[ $counts =~ ^([0-9]+)\ ([0-9]+)$ ]] || die "cannot count files"
pub=${BASH_REMATCH[1]} priv=${BASH_REMATCH[2]}
echo "files under $PREFIX/: $pub, other files: $priv" >&2
if [ "$pub" -gt 0 ] && [ "$priv" -gt 0 ]; then
  tr '\0' '\n' < "$tmp/all" | grep -av "^$PREFIX/" | head -20 >&2 || true # display only
  die "This PR changes $PREFIX/ (public) and private files together. Split it into two PRs: commits that touch $PREFIX/ are published with their messages."
fi

# Every commit of the PR on its own; merge commits only by their own changes (--cc), not what
# they bring from either parent (updating a branch from main stays allowed).
git rev-list "$mb..$head" > "$tmp/commits"
mixed=""
while IFS= read -r c; do
  git diff-tree -r --cc --root --no-commit-id --no-renames --name-only -z "$c" > "$tmp/one"
  counts=$(side "$tmp/one")
  [[ $counts =~ ^([0-9]+)\ ([0-9]+)$ ]] || die "cannot count files of $c"
  if [ "${BASH_REMATCH[1]}" -gt 0 ] && [ "${BASH_REMATCH[2]}" -gt 0 ]; then mixed="$mixed $c"; fi
done < "$tmp/commits"
[ -z "$mixed" ] || die "Commits that change $PREFIX/ and private files together:$mixed. Rewrite them so each commit touches only one side."

echo "public=$([ "$pub" -gt 0 ] && echo true || echo false)"
