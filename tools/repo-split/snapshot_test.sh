#!/usr/bin/env bash
# repo-split snapshot test: run the open tests of a snapshot without publishing it.
#
#   snapshot_test.sh <repo> <rev> [--max-skipped N] [-- pytest args]
#
# Builds the snapshot of <rev> exactly as an export would publish it (`export.sh list` from this
# directory: same conf, INCLUDE/EXCLUDE and deny rules), unpacks that tree and runs pytest on its
# open test files (test_*.py and *_test.py) with a clean environment: no PYTHONPATH (a closed
# checkout must not leak into the run, even one pointed at by the caller), no GIT_* variables
# and no PYTEST_* variables (the caller must not change what pytest collects and runs).
# One summary line on stdout:
#   snapshot <tree> files=<N> test_files=<T> collected=<C> passed=<P> failed=<F> errors=<E> skipped=<S> missing=<M>
# A skipped test never ran, so it fails the run unless --max-skipped N (integer >= 0, default 0)
# allows up to N of them; above N the run exits 1 and stderr names each skipped test and reason.
# Exit 0 only when every open test file was collected and every collected test was executed and
# passed (pytest 0, or 5 with no test files); 1 on a failed test, a collection error, a test file
# outside the collection, an executed-but-not-collected mismatch, a skipped count above the
# allowed one or any other pytest failure; 2 on usage errors, including a --max-skipped that is
# not an integer >= 0. Needs python3 with pytest on PATH.
set -euo pipefail
shopt -s inherit_errexit
export LC_ALL=C

usage() { printf '::error::usage: snapshot_test.sh <repo> <rev> [--max-skipped N] [-- pytest args]\n' >&2; exit 2; }
log() { printf '%s\n' "$*" >&2; }

[ "$#" -ge 2 ] || usage
repo=$1 rev=$2
shift 2
MAX_SKIPPED=0
while [ "$#" -gt 0 ]; do
  case $1 in
    --max-skipped) [ "$#" -ge 2 ] || usage; MAX_SKIPPED=$2; shift 2 ;;
    --) shift; break ;;
    *) usage ;;
  esac
done
case $MAX_SKIPPED in ''|*[!0-9]*) usage ;; esac
# Decimal digits only: $((10#N)) turns "08" into 8 (printf %d would read it as a bad octal).
MAX_SKIPPED=$((10#$MAX_SKIPPED))
[ -d "$repo" ] || usage

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# The snapshot, computed by the same code that publishes: conf and lists read the export.sh way.
mkdir "$tmp/list"
if ! (cd "$repo" && "$here/export.sh" list "$rev" "$tmp/list"); then
  log "snapshot_test: export.sh list failed"; exit 1
fi
[ -s "$tmp/list/tree" ] || { log "snapshot_test: export.sh list wrote no tree (old export.sh?)"; exit 1; }
tree=$(<"$tmp/list/tree")

# The file list and the expected tests come from the tree itself, never from the unpacked files:
# `git archive` applies export-ignore (.gitattributes of the tree or core.attributesFile), so a
# published test could silently vanish from the unpacking and from a list built on it.
mapfile -d '' -t TREE < <(git -C "$repo" ls-tree -r -z --name-only "$tree")
TESTS=()
for f in "${TREE[@]}"; do
  b=${f##*/}
  case $b in test_*.py|*_test.py) TESTS+=("$f") ;; esac
done

# Exactly the published tree, unpacked through a temporary index: read-tree + checkout-index
# apply no export-ignore, so what runs is what the tree lists. Not a checkout of <rev>, no view
# before EXCLUDE.
mkdir "$tmp/snap"
GIT_INDEX_FILE="$tmp/index" git -C "$repo" read-tree "$tree"
# --work-tree: a bare repository (a CI mirror, a shared clone) has none and checkout-index needs one.
GIT_INDEX_FILE="$tmp/index" git -C "$repo" --work-tree="$tmp/snap" checkout-index -a -f

cd "$tmp/snap"
mapfile -d '' -t ALL < <(find . ! -type d -print0 | sort -z)
if [ "${#ALL[@]}" -ne "${#TREE[@]}" ]; then
  log "snapshot_test: unpacked ${#ALL[@]} files but the tree lists ${#TREE[@]}: the unpacking lost or added files"
  exit 1
fi

# The pytest environment is not the caller's: PYTHONPATH could import a closed module from the
# private checkout, GIT_* variables could redirect git, PYTEST_* variables could change what
# pytest collects and runs (e.g. PYTEST_ADDOPTS=--setup-only would execute nothing).
unset PYTHONPATH
while IFS= read -r v; do unset "$v"; done < <(compgen -v | grep -E '^(GIT|PYTEST)_' || true)

# The collection list must not depend on the caller's output flags (-q/-v, also clustered as -vx,
# change the text of --collect-only): pytest itself writes the collected node ids to a file.
rc_collect=0
python3 - "$tmp/collect.out" "${TESTS[@]}" "$@" >"$tmp/collect.log" 2>"$tmp/collect.err" <<'PYEOF' || rc_collect=$?
import sys
import pytest

out = sys.argv[1]


class Ids:
    def pytest_collection_finish(self, session):
        with open(out, "w", encoding="utf-8") as fh:
            fh.writelines(item.nodeid + "\n" for item in session.items)


sys.exit(pytest.main(["-p", "no:cacheprovider", "--collect-only", *sys.argv[2:]], plugins=[Ids()]))
PYEOF
[ -f "$tmp/collect.out" ] || : >"$tmp/collect.out"

rc_run=0
python3 -m pytest -p no:cacheprovider -q --junitxml="$tmp/junit.xml" "${TESTS[@]}" "$@" \
  >"$tmp/run.out" 2>"$tmp/run.err" || rc_run=$?

# Numbers from pytest's machine output, never from its colored last line.
python3 - "$tmp/collect.out" "$tmp/junit.xml" "$tmp/nums" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

collect_path, junit_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
collected, files = 0, []
with open(collect_path, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        line = line.strip()
        if "::" not in line:
            continue
        collected += 1
        f = line.split("::", 1)[0]
        if f not in files:
            files.append(f)
tests = passed = failed = skipped = 0
errors = 1  # no report from pytest: count the run as errored
try:
    root = ET.parse(junit_path).getroot()
    ts = root if root.tag == "testsuite" else root.find(".//testsuite")
    tests = int(ts.get("tests", "0"))
    failed = int(ts.get("failures", "0"))
    errors = int(ts.get("errors", "0"))
    skipped = int(ts.get("skipped", "0"))
    passed = tests - failed - errors - skipped
except Exception:
    pass
with open(out_path, "w", encoding="utf-8") as out:
    out.write(f"{collected} {tests} {passed} {failed} {errors} {skipped}\n")
    out.writelines(f + "\n" for f in files)
PYEOF

read -r COLLECTED TOTAL PASSED FAILED ERRORS SKIPPED <"$tmp/nums"

# Every open test file of the snapshot must reach the collection; one outside it is an error.
# shortcut: ids are matched as exact relative paths (rootdir = snapshot root); a nested
# pytest.ini changing rootdir would report false missing, upgrade if a snapshot ever ships one.
MISSING=0
for f in "${TESTS[@]}"; do
  grep -qFx -- "$f" <(tail -n +2 "$tmp/nums") || MISSING=$((MISSING + 1))
done

printf 'snapshot %s files=%d test_files=%d collected=%d passed=%d failed=%d errors=%d skipped=%d missing=%d\n' \
  "$tree" "${#ALL[@]}" "${#TESTS[@]}" "$COLLECTED" "$PASSED" "$FAILED" "$ERRORS" "$SKIPPED" "$MISSING"

# A skipped test is one pytest never executed: the run fails on any of them unless the caller
# explicitly allowed their number. Names and reasons come from the JUnit testcase's skipped element.
skip_fail=0
if [ "$SKIPPED" -gt "$MAX_SKIPPED" ]; then
  printf 'snapshot_test: %d skipped tests exceed --max-skipped %d\n' "$SKIPPED" "$MAX_SKIPPED" >&2
  python3 - "$tmp/junit.xml" >&2 <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
ts = root if root.tag == "testsuite" else root.find(".//testsuite")
if ts is not None:
    for tc in ts.iter("testcase"):
        sk = tc.find("skipped")
        if sk is not None:
            msg = sk.get("message") or ""
            print(f"{tc.get('classname', '')}::{tc.get('name', '')}: {msg}")
PYEOF
  skip_fail=1
fi

ok=1
[ "$FAILED" -eq 0 ] || ok=0
[ "$ERRORS" -eq 0 ] || ok=0
[ "$MISSING" -eq 0 ] || ok=0
# Everything collected must actually have been executed (JUnit): an env var like
# PYTEST_ADDOPTS=--setup-only collects but runs nothing, which must not read as success.
[ "$TOTAL" -eq "$COLLECTED" ] || ok=0
if [ "${#TESTS[@]}" -gt 0 ]; then [ "$COLLECTED" -gt 0 ] || ok=0; fi
# The collection pass failing is a failure even if the run agrees with its list (review r4).
case $rc_collect in 0|5) ;; *) ok=0 ;; esac
case $rc_run in 0|5) ;; *) ok=0 ;; esac
if [ "$ok" -ne 1 ]; then
  for f in "$tmp/collect.err" "$tmp/run.err" "$tmp/run.out"; do
    [ ! -s "$f" ] || cat "$f" >&2
  done
  exit 1
fi
if [ "$skip_fail" -eq 1 ]; then exit 1; fi
