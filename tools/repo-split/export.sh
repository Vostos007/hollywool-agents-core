#!/usr/bin/env bash
# repo-split export: publish one subtree of a private repository to its public repository.
# Single source: hollywool-agents tools/repo-split (canon: public-private-split). Projects carry
# a pinned copy; `repo-split.sh status` reports drift from this source.
#
#   export.sh main              publish private main's <prefix>/ to public main (fast-forward only)
#   export.sh preview <N>       publish the checked-out PR merge commit to public preview/pr-<N>
#   export.sh check <rev>       guards only (no push): what would be published from <rev>
#   export.sh init              first publish to an empty public repo
#   export.sh list <rev> <dir>  snapshot only, no network: <dir>/map holds "public NUL private" pairs
#                               (private path relative to the prefix) for every included file,
#                               <dir>/public the public paths left after EXCLUDE (NUL-separated),
#                               <dir>/prefix the PREFIX as the shell parsed it, <dir>/tree the SHA
#                               of the snapshot tree (what an export would publish);
#                               for audit.py and snapshot_test.sh. The same guards as an export run first.
#
# Two schemes (SCHEME in the conf):
#   subtree (default)  public history = `git subtree split --prefix=<prefix>`; only for a new
#                      repository whose whole history was made under the public-private rule.
#   snapshot           for an existing repository, whose history is never published: every export
#                      is one new commit by the export bot on top of public main, whose tree is the
#                      INCLUDE list taken from <prefix> at the exported revision.
# Nothing is pushed unless the guards and gitleaks pass on the commits that would become public.
# Pushing needs GIT_SSH_COMMAND with the public repo's deploy key.
#
# Configuration (data, never executed), read from the trusted checkout in CI:
#   REPO_SPLIT_CONF (default .github/repo-split.conf), lines KEY=VALUE:
#     PUBLIC_REPO=owner/name    required
#     PREFIX=app                required, the exported directory
#     DENY_PATHS_EXTRA=<ERE>    optional, extra forbidden paths relative to the prefix
#     SCHEME=subtree|snapshot   optional, default subtree
#     INCLUDE=<path>[:<public>] snapshot only, one or more: a file or directory under the prefix
#                               that becomes public (an allow list: anything not listed stays private),
#                               at the same path or, with :<public>, at that path of the public tree
#                               (public-only files such as the public workflows live in the private
#                               repository under another name, e.g. INCLUDE=public/workflows:.github/workflows)
#     EXCLUDE=<path>            snapshot only, optional, repeatable: a path of the public tree removed
#                               again from the INCLUDEs
#     ADOPT=<sha>               snapshot only, optional: a public main commit made before this
#                               scheme (a pilot's first export), accepted as the starting point
#   REPO_SPLIT_DENY (default .github/repo-split.deny): required, one ERE per line, private markers
#     (host addresses, internal host names, database names). Never published: it lives outside
#     the prefix. Empty lines and lines starting with # are ignored.
set -euo pipefail
shopt -s inherit_errexit
# Bytes, not characters: in a UTF-8 locale an invalid byte in a name makes grep call the list
# binary and print nothing for a match.
export LC_ALL=C
# Objects as stored: a replace ref (under refs/replace/ or any GIT_REPLACE_REF_BASE) must not change
# what is published, and audit.py reads the same objects.
export GIT_NO_REPLACE_OBJECTS=1
unset GIT_REPLACE_REF_BASE
# Pathspecs parsed the documented way: these would make :(top) literal, globs literal or case-blind,
# and EXCLUDE would silently remove nothing.
unset GIT_LITERAL_PATHSPECS GIT_GLOB_PATHSPECS GIT_NOGLOB_PATHSPECS GIT_ICASE_PATHSPECS
# The root commit's files are part of the history to check: a user setting log.showRoot=false
# would hide them from git log here and inside gitleaks. Forced for every git this script starts,
# added after any settings the caller already passes this way (they stay in force).
cfg_n=${GIT_CONFIG_COUNT:-0}
# Decimal without leading zeros: bash would read 010 as octal 8 while git reads ten settings.
[[ $cfg_n =~ ^(0|[1-9][0-9]*)$ ]] || { printf '::error::GIT_CONFIG_COUNT is not a plain decimal number\n' >&2; exit 1; }
export "GIT_CONFIG_KEY_$cfg_n=log.showRoot" "GIT_CONFIG_VALUE_$cfg_n=true" GIT_CONFIG_COUNT=$((cfg_n + 1))

REPO_SPLIT_VERSION=2
CONF=${REPO_SPLIT_CONF:-.github/repo-split.conf}
DENY_FILE=${REPO_SPLIT_DENY:-.github/repo-split.deny}

log() { printf '%s\n' "$*" >&2; }
die() { printf '::error::%s\n' "$*" >&2; exit 1; }

conf() { # conf KEY: value of KEY=... (last wins); empty if absent
  [ -f "$CONF" ] || die "missing $CONF"
  sed -n "s/^$1=//p" "$CONF" | tail -n 1
}
read_split_config() {
PUBLIC_REPO=$(conf PUBLIC_REPO)
PREFIX=$(conf PREFIX)
DENY_PATHS_EXTRA=$(conf DENY_PATHS_EXTRA)
SCHEME=$(conf SCHEME); SCHEME=${SCHEME:-subtree}
[[ $PUBLIC_REPO =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "PUBLIC_REPO in $CONF must be owner/name"
REL_RE='^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$'
INCLUDES=() EXCLUDES=() ADOPT=
# A path part . or .. would leave the prefix (only PREFIX=. itself, in snapshot, means the root).
[ "$PREFIX" = . ] || [[ ! /$PREFIX/ =~ /\.\.?/ ]] || die "PREFIX in $CONF must not contain . or .. parts"
case $SCHEME in
  subtree) [[ $PREFIX =~ $REL_RE ]] || die "PREFIX in $CONF must be a relative directory" ;;
  snapshot)
    [[ $PREFIX = . || $PREFIX =~ $REL_RE ]] || die "PREFIX in $CONF must be . or a relative directory"
    list=$(sed -n 's/^INCLUDE=//p' "$CONF") # own assignment: a read error stops the export
    [ -z "$list" ] || mapfile -t INCLUDES <<<"$list"
    list=$(sed -n 's/^EXCLUDE=//p' "$CONF")
    [ -z "$list" ] || mapfile -t EXCLUDES <<<"$list"
    [ "${#INCLUDES[@]}" -gt 0 ] || die "SCHEME=snapshot needs at least one INCLUDE= in $CONF"
    for p in "${INCLUDES[@]}" "${EXCLUDES[@]}"; do
      # Plain names only, no . or .. part: nothing outside the prefix. INCLUDE may map src:dst.
      for q in "${p%%:*}" "${p#*:}"; do
        [[ $q =~ $REL_RE && ! /$q/ =~ /\.\.?/ ]] || die "INCLUDE/EXCLUDE in $CONF must be a relative path: $p"
      done
    done
    for p in "${EXCLUDES[@]}"; do [[ $p != *:* ]] || die "EXCLUDE in $CONF takes one public path: $p"; done
    ADOPT=$(conf ADOPT)
    [ -z "$ADOPT" ] || [[ $ADOPT =~ ^[0-9a-f]{40}$ ]] || die "ADOPT in $CONF must be a full commit SHA" ;;
  *) die "SCHEME in $CONF must be subtree or snapshot" ;;
esac
}
read_split_config
[ -s "$DENY_FILE" ] || die "missing or empty $DENY_FILE: list this repo's private markers (addresses, host names)"
DENY_EXTRA=$(grep -vE '^[[:space:]]*(#|$)' "$DENY_FILE" | paste -sd'|' -) || die "no patterns in $DENY_FILE"

PUBLIC_HTTPS=${PUBLIC_HTTPS:-https://github.com/$PUBLIC_REPO.git}
PUBLIC_SSH=${PUBLIC_SSH:-git@github.com:$PUBLIC_REPO.git}
GITLEAKS_IMAGE=ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f # v8.30.1

# Paths that must never appear in the public tree (relative to the prefix).
DENY_PATHS='(^|/)\.env($|\.)|\.(jks|keystore|p8|p12|pem|key|tfvars|sql|dump|mobileprovision|sqlite3?|db)$|(^|/)(key\.properties|google-services\.json|GoogleService-Info\.plist|dbconn\.php|repo-split\.(conf|deny|decisions|signals)|\.settings(_extra)?\.php|id_(rsa|ed25519|ecdsa))$|(^|/)inventory/'
[ -z "$DENY_PATHS_EXTRA" ] || DENY_PATHS="$DENY_PATHS|$DENY_PATHS_EXTRA"
# Private markers: never in public files, author fields or commit messages.
DENY_TEXT="BEGIN [A-Z ]*PRIVATE KEY|$DENY_EXTRA"
MAX_BYTES=$((5 * 1024 * 1024))
# Binary files allowed in public: images and fonts, and only when the bytes are that format
# (binary_ok below). Anything else binary stops the export.
BINARY_OK='\.(png|jpe?g|gif|webp|ico|ttf|otf|woff2?)$'
EMPTY_TREE=4b825dc642cb6eb9a060e54bf8d69288fbee4904

hex() { od -An -v -tx1 | tr -d ' \n'; } # stdin -> lowercase hex

# binary_ok <file> <name>: the content really is an image (for an image name) or a font (for a
# font name), checked at the start and, where the format has one, at the end, so an archive
# renamed to .png or appended after a picture does not pass. Images often carry the wrong image
# extension (a JPEG saved as .png), so any allowed image format is accepted for any image name.
binary_ok() {
  local f=$1 ext=${2##*.} head tail size riff
  ext=${ext,,}
  head=$(head -c 12 "$f" | hex)
  tail=$(tail -c 12 "$f" | hex)
  size=$(wc -c < "$f")
  case $ext in
    png|jpg|jpeg|gif|webp|ico)
      [[ $head == 89504e470d0a1a0a* && $tail == 0000000049454e44ae426082 ]] && return 0
      [[ $head == ffd8ff* && $tail == *ffd9 ]] && return 0
      [[ $head == 474946383[79]61* && $tail == *3b ]] && return 0
      if [[ $head =~ ^52494646([0-9a-f]{8})57454250$ ]]; then
        riff=${BASH_REMATCH[1]}
        [ $((16#${riff:6:2}${riff:4:2}${riff:2:2}${riff:0:2} + 8)) -eq "$size" ] && return 0
      fi
      [ "$ext" = ico ] && [[ $head == 00000100* ]] && return 0
      return 1 ;;
    ttf|otf|woff|woff2)
      [[ $head == 00010000* || $head == 74727565* || $head == 4f54544f* || $head == 774f4646* || $head == 774f4632* ]] ;;
    *) return 1 ;;
  esac
}


split_of() { git subtree split -q --prefix="$PREFIX" "$1"; }

BOT="hollywool-export <export@hollywool.invalid>"
TRAILER=Private-Commit

# snapshot_tree <rev>: the public tree of <rev>: the INCLUDE paths under the prefix, minus the
# EXCLUDE paths, at the same place relative to the prefix. Built in a private index, no checkout.
snapshot_tree() {
  local rev=$1 listdir=${2:-} tmp base inc exc n src dst from rel
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' RETURN
  if [ "$PREFIX" = . ]; then base=; else base=$PREFIX/; fi
  GIT_INDEX_FILE=$tmp/index git read-tree --empty
  : > "$tmp/all"; : > "$tmp/map"
  for inc in "${INCLUDES[@]}"; do
    src=${inc%%:*} dst=${inc#*:}
    from=$base$src
    git ls-tree -r -z --full-tree "$rev" -- "$from" > "$tmp/entries" # own statement: errors stop
    n=$(tr -cd '\000' < "$tmp/entries" | wc -c)
    [ "$n" -gt 0 ] || die "INCLUDE=$inc matches nothing at $rev"
    # Only plain files: a symbolic link could point outside, a submodule is another repository.
    n=0; tr '\000' '\n' < "$tmp/entries" | grep -avE '^100(644|755) blob ' > "$tmp/odd" || n=$?
    [ "$n" -le 1 ] || die "entry check failed"
    [ ! -s "$tmp/odd" ] || die "INCLUDE=$inc holds a symbolic link or submodule"
    # ls-tree printed paths from the root: "<mode> blob <sha>TAB<prefix>/<src>[/<rest>]" becomes
    # "<mode> blob <sha>TAB<dst>[/<rest>]".
    while IFS= read -r -d '' n; do
      rel=${n#*$'\t'}
      [[ $rel == "$from" || $rel == "$from"/* ]] || die "unexpected path under INCLUDE=$inc"
      rel=${rel#"$from"}
      printf '%s\t%s%s\0' "${n%%$'\t'*}" "$dst" "$rel"
      # public path, then the private path relative to the prefix (as DENY_PATHS reads it)
      printf '%s%s\0%s%s\0' "$dst" "$rel" "$src" "$rel" >> "$tmp/map"
    done < "$tmp/entries" > "$tmp/moved"
    cat "$tmp/moved" >> "$tmp/all"
    GIT_INDEX_FILE=$tmp/index git update-index -z --index-info < "$tmp/moved"
  done
  # Two INCLUDEs landing on one public path: the later one would silently win.
  # Whole names, NUL-separated: a tab or newline inside a name cannot fake or hide a duplicate.
  cut -z -f2- < "$tmp/all" | sort -z | uniq -z -d > "$tmp/dups"
  [ ! -s "$tmp/dups" ] || die "two INCLUDEs give the same public path: $(head -z -n 1 "$tmp/dups" | tr '\000' ' ')"
  # A public name inside another one (a file out/doc and out/doc/x): git keeps only the later one.
  GIT_INDEX_FILE=$tmp/index git ls-files -z > "$tmp/indexed"
  n=$(tr -cd '\000' < "$tmp/indexed" | wc -c); rel=$(tr -cd '\000' < "$tmp/all" | wc -c)
  [ "$n" = "$rel" ] \
    || die "one INCLUDE gives a file where another gives a directory"
  for exc in "${EXCLUDES[@]}"; do
    # top: from the repository root, whatever directory the script runs in; literal: pr_lists adds
    # file names here, and a name is not a pattern
    GIT_INDEX_FILE=$tmp/index git rm -r -q -f --cached --ignore-unmatch -- ":(top,literal)$exc" > /dev/null
  done
  # A mapped file keeps its private name only here: the forbidden-path list applies to it too
  # (guards check the public name). INCLUDE=docs:manual must not publish docs/private/x.
  # The kept paths are read from the tree that is published, not from the index: no pathspec,
  # no cwd, nothing that could make the list differ from what write-tree stores.
  local -A kept=()
  local tree
  tree=$(GIT_INDEX_FILE=$tmp/index git write-tree)
  git ls-tree -r -z --name-only --full-tree "$tree" > "$tmp/kept"
  while IFS= read -r -d '' n; do kept[$n]=1; done < "$tmp/kept"
  : > "$tmp/srcs"
  while IFS= read -r -d '' n && IFS= read -r -d '' rel; do
    [ -z "${kept[$n]:-}" ] || printf '%s\0' "$rel" >> "$tmp/srcs"
  done < "$tmp/map"
  n=0; grep -zaE "$DENY_PATHS" "$tmp/srcs" > "$tmp/bad" || n=$?
  [ "$n" -le 1 ] || die "path check failed"
  [ ! -s "$tmp/bad" ] || die "forbidden private paths would become public: $(tr '\000' ' ' < "$tmp/bad")"
  [ -z "$listdir" ] || { cp "$tmp/map" "$listdir/map" && cp "$tmp/kept" "$listdir/public" \
    && printf '%s' "$PREFIX" > "$listdir/prefix"; } || die "list copy failed"
  echo "$tree"
}

# who <rev>: "author|committer" of one commit.
who() { git log -1 --format='%an <%ae>|%cn <%ce>' "$1"; }

# snapshot_of <rev> <parent> [always]: commit of <rev>'s public tree on top of <parent> (empty:
# first commit). Prints <parent> itself when the tree has not changed, unless "always" is given. Author, committer and message
# are fixed: nothing of the private commit is published except its SHA in a trailer.
snapshot_of() {
  local rev=$1 parent=$2 always=${3:-} tree src ptree
  tree=$(snapshot_tree "$rev")
  if [ -n "$parent" ] && [ -z "$always" ]; then
    ptree=$(git rev-parse "$parent^{tree}")
    if [ "$tree" = "$ptree" ]; then echo "$parent"; return; fi
  fi
  src=$(git rev-parse "$rev^{commit}")
  GIT_AUTHOR_NAME=${BOT% <*} GIT_AUTHOR_EMAIL=export@hollywool.invalid \
  GIT_COMMITTER_NAME=${BOT% <*} GIT_COMMITTER_EMAIL=export@hollywool.invalid \
    git commit-tree "$tree" ${parent:+-p "$parent"} -m "Export snapshot" -m "$TRAILER: $src"
}

# Rebuild the previous release from its committed allow list. Never execute
# historical code or use historical rules to select files for the new release.
previous_snapshot_tree() (
  local src=$1 repo=$PUBLIC_REPO prefix=$PREFIX old
  old=$(mktemp -d)
  trap 'rm -rf "$old"' EXIT
  [[ $(git ls-tree "$src" -- .github/repo-split.conf) == "100644 blob "* ]] \
    || die "previous release needs a regular committed split config"
  CONF=$old/config
  git cat-file blob "$src:.github/repo-split.conf" > "$CONF"
  read_split_config
  [[ $SCHEME = snapshot && $PUBLIC_REPO = "$repo" && $PREFIX = "$prefix" ]] \
    || die "previous snapshot repository or prefix mismatch"
  snapshot_tree "$src"
)

# trusted_public_main <pub> <rev>: public main is exactly what an earlier export published, from
# an ancestor of <rev>. Refuses a commit pushed to public main by anyone else (the next snapshot
# would silently overwrite it) and an export older than the last one.
trusted_public_main() {
  local pub=$1 rev=$2 src
  if [ -n "$ADOPT" ] && [ "$pub" = "$ADOPT" ]; then return 0; fi
  [ "$(who "$pub")" = "$BOT|$BOT" ] \
    || die "public main $pub was not made by the export: bring the change into the private repository, then set ADOPT=$pub"
  src=$(git log -1 --format="%(trailers:key=$TRAILER,valueonly)" "$pub" | head -n 1)
  [[ $src =~ ^[0-9a-f]{40}$ ]] || die "public main $pub has no $TRAILER trailer"
  git cat-file -e "$src^{commit}" 2>/dev/null || die "public main was exported from $src, which this checkout does not have"
  local prior
  prior=$(previous_snapshot_tree "$src")
  [ "$prior" = "$(git rev-parse "$pub^{tree}")" ] \
    || die "public main $pub differs from the snapshot of $src: it was changed outside the export"
  git merge-base --is-ancestor "$src" "$rev" || die "public main was exported from $src, not an ancestor of $rev: refusing to go back"
}

# snapshot_shape <pub> <tip>: exactly one new commit, child of public main (none for a first
# export), made by the bot.
snapshot_shape() {
  local pub=$1 tip=$2
  [ "$(git rev-parse "$tip^@")" = "$pub" ] || die "snapshot is not one commit on top of public main"
  [ "$(who "$tip")" = "$BOT|$BOT" ] || die "snapshot commit is not by the export bot"
}

# Called as its own statement, never inside $( ): there errexit is off and a failed fetch would
# leave an older refs/public/main in place.
fetch_public_main() {
  if git show-ref -q --verify refs/public/main; then git update-ref -d refs/public/main; fi
  git fetch -q --no-tags "$PUBLIC_HTTPS" "+refs/heads/main:refs/public/main"
}

# rewritten <base> <tip> <source>: every commit to publish is a split commit, never an original
# commit of the private history. git subtree split keeps an original commit as a parent when
# the prefix was removed and brought back; through it the whole private tree would go public.
rewritten() {
  local base=$1 tip=$2 src=$3 tmp all own
  tmp=$(mktemp -d)
  if [ -n "$base" ]; then
    git rev-list "$tip" --not "$base" > "$tmp/all"
    git rev-list "$tip" --not "$base" "$src" > "$tmp/own"
  else
    git rev-list "$tip" > "$tmp/all"
    git rev-list "$tip" --not "$src" > "$tmp/own"
  fi
  all=$(wc -l < "$tmp/all"); own=$(wc -l < "$tmp/own")
  rm -rf "$tmp"
  [ "$all" -eq "$own" ] || die "the split history contains $((all - own)) original private commit(s); \
the prefix was probably deleted and restored. Publishing would expose the private tree."
}

# Published metadata of every commit in a range: author, committer and full message.
messages() { git log --format='%an <%ae>%n%cn <%ce>%n%B' "$1"; }

# guards <base> <tip>: checks every commit in base..tip (the commits that become public).
# An empty base means the whole history of tip (first publish).
guards() {
  local base=$1 tip=$2 range bad from
  if [ -n "$base" ]; then range="$base..$tip" from=$base; else range=$tip from=$EMPTY_TREE; fi
  [ "$base" = "$tip" ] && { log "nothing new to publish"; return 0; }
  log "commits to publish:"; git log --format='  %h %an: %s' "$range" >&2

  # Every git command writes to its own file as its own statement: inside a { a; b; } | c
  # group or an `|| true`, a failing git command would be lost and the check would pass.
  local tmp rc
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' RETURN

  # -m: a merge commit's own changes (against each parent) are checked too; plain git log skips
  # them. --no-renames and -z: every path is listed raw, never quoted or as a rename pair.
  # The tree diff base..tip catches whatever the final tree adds.
  git log -m --root -z --no-renames --format= --name-only --diff-filter=d "$range" > "$tmp/paths"
  git diff -z --no-renames --name-only --diff-filter=d "$from" "$tip" >> "$tmp/paths"
  tr '\0' '\n' < "$tmp/paths" > "$tmp/files"
  rc=0; grep -aE "$DENY_PATHS" "$tmp/files" > "$tmp/bad" || rc=$?
  [ "$rc" -le 1 ] || die "path check failed"
  bad=$(sort -u "$tmp/bad")
  [ -z "$bad" ] || die "forbidden paths would become public: $(tr '\n' ' ' <<<"$bad")"

  git log -m --root -p --no-renames --format='%an %ae %cn %ce%n%B' "$range" > "$tmp/text"
  git diff --no-renames "$from" "$tip" >> "$tmp/text"
  rc=0; grep -aoE "$DENY_TEXT" "$tmp/text" > "$tmp/bad" || rc=$?
  [ "$rc" -le 1 ] || die "text check failed"
  bad=$(sort -u "$tmp/bad")
  [ -z "$bad" ] || die "private addresses or keys in the diff or a commit message: $bad"

  # Every (path, blob) pair that becomes public, from each commit and merge parent, not only the
  # final tree: size, raw content and type. Binary files and files whose diff an attribute hides
  # have no text patch, so the checks above and gitleaks would not see them.
  # Lists go to files first so a failing git command stops the export (set -e) instead of
  # ending a loop early. Blobs are read from a file: grep -q at the end of a pipe can exit
  # early, and with pipefail the producer's SIGPIPE would turn a match into a pass.
  local meta path sha type size nul attr old oldnul
  git log -m --root --no-renames --raw --no-abbrev -z --format= --diff-filter=d "$range" > "$tmp/raw"
  while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
    sha=$(cut -d' ' -f4 <<<"$meta")
    [[ $sha =~ ^[0-9a-f]{40}$ ]] || die "cannot parse: $meta"
    type=$(git cat-file -t "$sha") # own command: a failure stops the export
    [ "$type" = blob ] || die "not a file (submodule?): $path"
    size=$(git cat-file -s "$sha")
    [ "$size" -le "$MAX_BYTES" ] || die "file over 5 MB in the history to publish: $path"
    git cat-file blob "$sha" > "$tmp/blob"
    rc=0; grep -aqE "$DENY_TEXT" "$tmp/blob" || rc=$?
    case $rc in 0) die "private addresses or keys in: $path" ;; 1) ;; *) die "grep failed on: $path" ;; esac
    # Binary as git decides it: a NUL byte in the first 8000 bytes.
    nul=$(head -c 8000 "$tmp/blob" | tr -dc '\000' | wc -c)
    if [ "$nul" -gt 0 ]; then
      # Whole name, anchored at its end (a newline inside a name cannot fake the extension).
      [[ ${path,,} =~ $BINARY_OK ]] || die "binary file of a type not allowed in public: $path"
      binary_ok "$tmp/blob" "$path" || die "binary file whose content is not its declared format: $path"
    else
      # Text that replaces a binary version gets a binary diff, so gitleaks never sees it as
      # a patch: collect such blobs for a direct scan below.
      old=$(cut -d' ' -f3 <<<"$meta")
      if [[ $old =~ ^[0-9a-f]{40}$ && ! $old =~ ^0+$ ]]; then
        git cat-file blob "$old" > "$tmp/old"
        oldnul=$(head -c 8000 "$tmp/old" | tr -dc '\000' | wc -c) # own assignment: errors stop
        if [ "$oldnul" -gt 0 ]; then
          mkdir -p "$tmp/scan"; cp "$tmp/blob" "$tmp/scan/$sha"
        fi
      fi
      # A text file must reach gitleaks as a patch: no attribute may hide or convert its diff.
      attr=$(git check-attr diff -- "$path" | sed 's/.*: diff: //')
      [ "$attr" = unspecified ] || [ "$attr" = set ] \
        || die "diff attribute '$attr' would hide this file from the secret scan: $path"
    fi
  done < "$tmp/raw"

  # gitleaks over exactly the commits that become public; inline gitleaks:allow comments are
  # ignored (the commit under check could carry them). The ignore file comes from
  # GITLEAKS_IGNORE when set: the preview job passes the trusted base's copy, so a PR cannot
  # allow its own secret by editing app/.gitleaksignore. Without it the list is the one of the
  # checkout that runs this script: `check <rev>` on an untrusted checkout must pass GITLEAKS_IGNORE.
  local ignore_file=${GITLEAKS_IGNORE:-$PREFIX/.gitleaksignore}
  # Trusted config: without --config gitleaks reads .gitleaks.toml from the scanned directory,
  # i.e. from the commit under check, which could allowlist its own secret. --config wins over
  # GITLEAKS_CONFIG(_TOML) and the target's .gitleaks.toml; the built-in rules, nothing else.
  printf '[extend]\nuseDefault = true\n' >"$tmp/gitleaks.toml"
  # Trusted ignore list: gitleaks also reads .gitleaksignore by itself, from the scanned source
  # and from its working directory, even next to --gitleaks-ignore-path. Both were the checkout
  # of the commit under check, which could list its own secret. So gitleaks scans the git
  # directory (no work tree, nothing a commit can place there) from an empty directory, and
  # the range is resolved to commit ids (the git directory's HEAD is not this checkout's).
  local gitdir scan_range
  gitdir=$(git rev-parse --path-format=absolute --git-common-dir)
  scan_range=$(git rev-parse --verify "$tip^{commit}")
  [ -z "$base" ] || scan_range="$(git rev-parse --verify "$base^{commit}")..$scan_range"
  mkdir "$tmp/cwd"
  if [ -n "${GITLEAKS_BIN:-}" ]; then
    # Self-hosted runner without docker: a pinned binary installed by the host (same version).
    # gitleaks 8.30.1 linux_x64, checked against the release checksums.txt
    printf '%s  %s\n' 88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509 "$GITLEAKS_BIN" \
      | sha256sum -c --status - || die "GITLEAKS_BIN is not gitleaks 8.30.1 (sha256 mismatch)"
    # absolute path: the scans below run from "$tmp/cwd", where a relative path would not resolve
    local gitleaks_bin
    gitleaks_bin=$(realpath -- "$GITLEAKS_BIN") || die "GITLEAKS_BIN does not resolve"
    local ignore=()
    [ -f "$ignore_file" ] && ignore=(--gitleaks-ignore-path "$(realpath "$ignore_file")")
    (cd "$tmp/cwd" && "$gitleaks_bin" git "$gitdir" --config "$tmp/gitleaks.toml" --log-opts="-m --root $scan_range" --redact --no-banner --ignore-gitleaks-allow "${ignore[@]}") \
      || die "gitleaks found a secret in the commits to publish"
    messages "$range" | (cd "$tmp/cwd" && "$gitleaks_bin" stdin --config "$tmp/gitleaks.toml" --redact --no-banner --ignore-gitleaks-allow) \
      || die "gitleaks found a secret in a commit message or author field"
    if [ -d "$tmp/scan" ]; then
      (cd "$tmp/cwd" && "$gitleaks_bin" dir "$tmp/scan" --config "$tmp/gitleaks.toml" --redact --no-banner --ignore-gitleaks-allow) \
        || die "gitleaks found a secret in a text file that replaced a binary one"
    fi
  else
    local ignore=() mounts=(-v "$gitdir:/repo:ro" -v "$tmp/gitleaks.toml:/gitleaks.toml:ro")
    if [ -f "$ignore_file" ]; then
      mounts+=(-v "$(realpath "$ignore_file"):/gitleaksignore:ro")
      ignore=(--gitleaks-ignore-path /gitleaksignore)
    fi
    docker run --rm --user "$(id -u):$(id -g)" "${mounts[@]}" -e HOME=/tmp -w /tmp \
      "$GITLEAKS_IMAGE" git /repo --config /gitleaks.toml --log-opts="-m --root $scan_range" --redact --no-banner --ignore-gitleaks-allow "${ignore[@]}" \
      || die "gitleaks found a secret in the commits to publish"
    messages "$range" | docker run --rm -i --user "$(id -u):$(id -g)" -e HOME=/tmp -w /tmp \
      -v "$tmp/gitleaks.toml:/gitleaks.toml:ro" "$GITLEAKS_IMAGE" stdin --config /gitleaks.toml --redact --no-banner --ignore-gitleaks-allow \
      || die "gitleaks found a secret in a commit message or author field"
    if [ -d "$tmp/scan" ]; then
      docker run --rm --user "$(id -u):$(id -g)" -v "$tmp/scan:/scan:ro" -e HOME=/tmp -w /tmp \
        -v "$tmp/gitleaks.toml:/gitleaks.toml:ro" "$GITLEAKS_IMAGE" dir /scan --config /gitleaks.toml --redact --no-banner --ignore-gitleaks-allow \
        || die "gitleaks found a secret in a text file that replaced a binary one"
    fi
  fi
  log "guards passed"
}

cmd=${1:?usage: export.sh main | preview <N> | check <rev> | init [--push]}
[ "$cmd" = list ] || [ -d "$PREFIX" ] || { log "no $PREFIX/ yet: nothing to export"; exit 0; }

# The public repository has no ref at all (checked as its own statement).
public_is_empty() {
  local refs; refs=$(mktemp)
  # Checked explicitly: callers use this function after ||, where errexit does not apply.
  if ! git ls-remote "$PUBLIC_HTTPS" > "$refs"; then rm -f "$refs"; die "cannot list the public repository"; fi
  if [ -s "$refs" ]; then rm -f "$refs"; return 1; fi
  rm -f "$refs"
}

# same_lists_as_base: the conf and deny list in use (from main in CI) equal the ones of HEAD^1,
# the base of the PR merge commit. A workflow re-run after main changed its lists would apply
# the new allow list to an old tree; refuse it: push to the PR or update it from main.
same_lists_as_base() {
  local f=.github/repo-split.conf d=.github/repo-split.deny base used
  base=$(git rev-parse "HEAD^1:$f"); used=$(git hash-object "$CONF") # own statements: an error stops
  [ "$base" = "$used" ] \
    || die "$CONF is not the one of this PR's base (main changed it): update the PR from main"
  base=$(git rev-parse "HEAD^1:$d"); used=$(git hash-object "$DENY_FILE")
  [ "$base" = "$used" ] \
    || die "$DENY_FILE is not the one of this PR's base (main changed it): update the PR from main"
}

# pr_lists: the INCLUDE list for the preview of a PR (HEAD is its merge commit, HEAD^1 the
# base whose conf is in use). The trusted list stays, with the changes an ordinary PR needs:
#   - an INCLUDE the PR drops shrinks to the files it opened in the base that the PR left as they
#     were, so a new file beside them and new text in a file the PR closes stay closed. An edited
#     file stays when another line of the PR opens it under the same name. A line left behind for
#     a deleted path still stops here: after the merge it would stop the export of main;
#   - an EXCLUDE the PR adds hides what the PR changed or created under it, for the same reason;
#   - an INCLUDE the PR adds counts only for a file the PR creates. It is exposed like any edit
#     of an open file: before review, after the same guards. Anything the base already holds stays
#     closed until the merge: a path that exists there, a path under a private rule of the base,
#     a mapping or a directory.
# Whatever the line, a file whose exact content the base holds only in private files is left out: a
# private file moved or copied under an open name opens with the merge, after the review.
# Lines that do not count are named in the log and left out, as before.
pr_lists() {
  local conf=.github/repo-split.conf dec=.github/repo-split.decisions pfx= tmp inc src n why rule sha tree new exc list
  local -A listed=() trusted=() closed=() older=()
  local -A shown=() changed=()
  local kept=() rules=() lines=() hidden=()
  [ "$PREFIX" = . ] || pfx=$PREFIX/
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' RETURN
  git ls-tree HEAD -- "$conf" > "$tmp/entry"
  [[ $(<"$tmp/entry") == "100644 blob "* ]] || die "the PR must keep $conf a regular file"
  git cat-file blob "HEAD:$conf" > "$tmp/conf"
  # Bash cuts or drops a NUL depending on how a line is read: one line could mean two names.
  tr -d '\0' < "$tmp/conf" | cmp -s - "$tmp/conf" || die "$conf of the PR must not contain NUL bytes"
  sed -n 's/^INCLUDE=//p' "$tmp/conf" > "$tmp/lines"
  mapfile -t lines < "$tmp/lines" # keeps a last line without a newline, as the main export does
  # "x" and "x:x" are one line: both sides are compared as source:public, as run_fast_tests.py does.
  for inc in "${lines[@]}"; do [ -z "$inc" ] || listed[${inc%%:*}:${inc#*:}]=1; done
  # Read and checked as the export of main does: a line it would refuse stops the preview too.
  list=$(sed -n 's/^EXCLUDE=//p' "$tmp/conf")
  [ -z "$list" ] || mapfile -t hidden <<<"$list"
  for exc in "${hidden[@]}"; do
    [[ $exc =~ $REL_RE && ! /$exc/ =~ /\.\.?/ ]] \
      || die "EXCLUDE of the PR must be one relative public path: $(printf %q "$exc")"
  done

  for inc in "${INCLUDES[@]}"; do
    trusted[${inc%%:*}:${inc#*:}]=1
    if [ -z "${listed[${inc%%:*}:${inc#*:}]:-}" ]; then
      git ls-tree -r -z --name-only HEAD -- "$pfx${inc%%:*}" > "$tmp/entry"
      git ls-tree -r -z --name-only HEAD^1 -- "$pfx${inc%%:*}" > "$tmp/before"
      sort -z "$tmp/entry" "$tmp/before" | uniq -z -d > "$tmp/both"
      git diff-tree -r -z --name-only --no-renames HEAD^1 HEAD -- "$pfx${inc%%:*}" > "$tmp/diff"
      changed=()
      while IFS= read -r -d '' n; do changed[$n]=1; done < "$tmp/diff"
      log "dropped by the PR, only its older files stay in this preview: $inc"
      while IFS= read -r -d '' n; do
        # An unusual name could act as a pattern or a mapping in the list: leave the file out.
        [[ $n =~ $REL_RE ]] || { log "not in this preview (unusual name)"; continue; }
        rule=${n#"$pfx${inc%%:*}"}
        if [ -n "${changed[$n]:-}" ]; then
          src=${inc%%:*}$rule new=${inc#*:}$rule why=closed
          for exc in "${!listed[@]}"; do # does a line of the PR still give this file this name?
            if [ "$src:$new" = "$exc" ] || { [[ $src == "${exc%%:*}"/* ]] \
              && [ "$new" = "${exc#*:}${src#"${exc%%:*}"}" ]; }; then why=; fi
          done
          [ -z "$why" ] || { log "not in this preview (closed and changed by the PR): $new"; continue; }
        fi
        kept+=("${inc%%:*}$rule:${inc#*:}$rule")
        older[${inc#*:}$rule]=1
      done < "$tmp/both"
      continue
    fi
    kept+=("$inc")
  done

  # Blobs of the base outside its own public tree. Public main may lag behind the base.
  git ls-tree -r HEAD^1 > "$tmp/base"
  tree=$(snapshot_tree HEAD^1)
  git ls-tree -r "$tree" > "$tmp/pub"
  git ls-tree -r -z "$tree" > "$tmp/entry"
  while IFS= read -r -d '' n; do shown[${n#*$'\t'}]=${n%%$'\t'*}; done < "$tmp/entry"
  awk '{print $3}' "$tmp/base" > "$tmp/base.ids"
  awk '{print $3}' "$tmp/pub" > "$tmp/pub.ids"
  while IFS= read -r sha; do closed[$sha]=1; done < "$tmp/base.ids"
  while IFS= read -r sha; do unset "closed[$sha]"; done < "$tmp/pub.ids"
  sha=$(git hash-object -t blob /dev/null) # own statement: an error stops
  unset "closed[$sha]" # an empty file tells nothing
  git ls-tree HEAD^1 -- "$dec" > "$tmp/entry"
  if [ -s "$tmp/entry" ]; then
    git cat-file blob "HEAD^1:$dec" > "$tmp/dec"
    awk -F'\t' '$1 == "private" {print $2}' "$tmp/dec" > "$tmp/rules"
    mapfile -t rules < "$tmp/rules"
  fi

  for inc in "${lines[@]}"; do
    if [ "${inc%%:*}" = "${inc#*:}" ]; then inc=${inc%%:*}; fi # x:x is x
    [ -n "$inc" ] && [ -z "${trusted[${inc%%:*}:${inc#*:}]:-}" ] || continue
    trusted[${inc%%:*}:${inc#*:}]=1 why=
    src=$pfx$inc
    if ! [[ $inc =~ $REL_RE && ! /$inc/ =~ /\.\.?/ ]]; then why="not a plain path"
    else
      git ls-tree HEAD -- "$src" > "$tmp/entry"
      git ls-tree HEAD^1 -- "$src" > "$tmp/before"
      n=$(<"$tmp/entry")
      if ! [[ $n =~ ^100(644|755)\ blob\ ([0-9a-f]{40})$'\t' ]]; then why="not a regular file"
      elif [ -s "$tmp/before" ]; then why="the base already has it"
      else
        for rule in "${rules[@]}"; do
          for n in "$src" "$inc"; do # the private and the public name, as audit.py reads a rule
            if [ "$n" = "$rule" ] || [[ $rule == */ && $n == "$rule"* ]]; then why="private rule $rule"; fi
          done
        done
      fi
    fi
    # A file of a dropped line may still hold this public name. A clash with a line the PR keeps
    # is not hidden here: it would stop the export of main too, so snapshot_tree refuses it.
    if [ -n "$inc" ] && [ -n "${older[$inc]:-}" ]; then why="a file of a dropped line has this public name"; fi
    if [ -n "$why" ]; then log "not in this preview ($why): $inc"
    else log "new in the PR: $inc"; kept+=("$inc"); fi
  done
  INCLUDES=("${kept[@]}")
  tree=$(snapshot_tree HEAD)
  git ls-tree -r -z "$tree" > "$tmp/entry"
  while IFS= read -r -d '' n; do
    new=${n%%$'\t'*} n=${n#*$'\t'}
    sha=${new##* } why=
    [ -z "${closed[$sha]:-}" ] || why="a copy of a private file"
    if [ "${shown[$n]:-}" != "$new" ]; then
      for exc in "${hidden[@]}"; do
        if [[ $n == "$exc" || $n == "$exc"/* ]]; then why="closed and changed by the PR"; fi
      done
    fi
    [ -n "$why" ] || continue
    log "not in this preview ($why): $(printf %q "$n")"
    EXCLUDES+=("$n")
  done < "$tmp/entry"
}

if [ "$SCHEME" = snapshot ]; then
  case "$cmd" in
    list)
      rev=${2:?revision} dir=${3:?output directory}
      [ -d "$dir" ] && [ -z "$(ls -A "$dir")" ] || die "list needs an empty existing directory"
      tree=$(snapshot_tree "$rev" "$dir")
      printf '%s\n' "$tree" > "$dir/tree"
      ;;
    main)
      fetch_public_main
      pub=$(git rev-parse refs/public/main)
      trusted_public_main "$pub" HEAD
      if [ -n "$ADOPT" ] && [ "$pub" = "$ADOPT" ]; then tip=$(snapshot_of HEAD "$pub" always); else tip=$(snapshot_of HEAD "$pub"); fi
      [ "$tip" = "$pub" ] && { log "public main is up to date"; exit 0; }
      snapshot_shape "$pub" "$tip"
      guards "$pub" "$tip"
      git push "$PUBLIC_SSH" "$tip:refs/heads/main" # fast-forward only: a moved public main refuses
      echo "published snapshot $tip to public main" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
      ;;
    preview|check)
      if [ "$cmd" = preview ]; then n=${2:?PR number}; src=HEAD; else src=${2:-HEAD}; fi
      if [ "$cmd" = preview ]; then same_lists_as_base; fi
      fetch_public_main
      pub=$(git rev-parse refs/public/main)
      if [ "$cmd" = preview ]; then pr_lists; fi
      tip=$(snapshot_of "$src" "$pub")
      if [ "$tip" != "$pub" ]; then snapshot_shape "$pub" "$tip"; fi
      guards "$pub" "$tip"
      if [ "$cmd" = check ]; then echo "$tip"; exit 0; fi
      git push --force "$PUBLIC_SSH" "$tip:refs/heads/preview/pr-$n"
      echo "tip=$tip" >>"${GITHUB_OUTPUT:-/dev/null}"
      ;;
    init)
      public_is_empty || die "public repository is not empty: use export.sh main"
      tip=$(snapshot_of HEAD "")
      snapshot_shape "" "$tip"
      guards "" "$tip"
      [ "${2:-}" = --push ] || { log "checked; run init --push to publish"; echo "$tip"; exit 0; }
      git push "$PUBLIC_SSH" "$tip:refs/heads/main"
      echo "published snapshot $tip to public main (first publish)" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
      ;;
    *) die "unknown command $cmd" ;;
  esac
  exit 0
fi

case "$cmd" in
  main)
    tip=$(split_of HEAD)
    fetch_public_main
    pub=$(git rev-parse refs/public/main)
    log "private main -> $tip; public main = $pub"
    [ "$tip" = "$pub" ] && { log "public main is up to date"; exit 0; }
    git merge-base --is-ancestor "$pub" "$tip" || die "public main has commits that are not in private $PREFIX/ (someone pushed there directly). \
Bring them in with a private PR: git fetch $PUBLIC_HTTPS main && git subtree merge --prefix=$PREFIX FETCH_HEAD (merge with a merge commit, not squash)."
    rewritten "$pub" "$tip" HEAD
    guards "$pub" "$tip"
    git push "$PUBLIC_SSH" "$tip:refs/heads/main"
    echo "published $tip to public main" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
    ;;
  preview)
    n=${2:?PR number}
    tip=$(split_of HEAD)
    fetch_public_main
    pub=$(git rev-parse refs/public/main)
    base=$(git merge-base "$pub" "$tip" || true)
    [ -n "$base" ] || die "export of this PR does not share history with public main"
    rewritten "$base" "$tip" HEAD
    guards "$base" "$tip"
    git push --force "$PUBLIC_SSH" "$tip:refs/heads/preview/pr-$n"
    echo "tip=$tip" >>"${GITHUB_OUTPUT:-/dev/null}"
    ;;
  check)
    src=${2:-HEAD}
    tip=$(split_of "$src")
    fetch_public_main
    pub=$(git rev-parse refs/public/main)
    base=$(git merge-base "$pub" "$tip")
    rewritten "$base" "$tip" "$src"
    guards "$base" "$tip"
    echo "$tip"
    ;;
  init)
    # A brand-new repository only (canon public-private-split: an existing private repository's
    # history is never published). The public repository must have no main yet.
    tip=$(split_of HEAD)
    # Empty means no ref at all: a repository with only master or tags is not new either.
    public_is_empty || die "public repository is not empty (public main already exists or other refs): use export.sh main"
    rewritten "" "$tip" HEAD
    guards "" "$tip"
    [ "${2:-}" = --push ] || { log "checked; run init --push to publish"; echo "$tip"; exit 0; }
    git push "$PUBLIC_SSH" "$tip:refs/heads/main"
    echo "published $tip to public main (first publish)" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
    ;;
  *) die "unknown command $cmd" ;;
esac
