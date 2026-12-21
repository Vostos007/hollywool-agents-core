# BRIEF lane-startup-hardening

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/lane-startup-hardening/`
Tests: `<home>/Dev/Hollywool-BITRIX/.venv/bin/python -m pytest orchestration/tests -q -p no:cacheprovider --ignore=orchestration/tests/test_acceptance_check.py --ignore=orchestration/tests/test_merge_controller.py`
(baseline today: 435 passed, 1 skipped, 1 failed = `test_lane_start.py::test_run_requires_from`, pre-existing path bug — name it, do not touch it).
Read `AGENTS.md`, `orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `manifest.yaml` header (every edited `own` file needs its sha256 updated there — `orchestration/tests/test_hooks_contract.py::test_manifest_sha_matches_repo_files` enforces it).

## Why (owner, 2026-09-17, verbatim)
«нам не нужны заплатки, нужны системные решения, которые будут долговечные… будут переживать различные изменения». Today the coordinator raised 9 lanes and hit five startup traps, each worked around by hand. Each must be closed in the tool so no coordinator ever meets it again.

## Objective
1. **Effort flag is validated against the real CLI, not assumed.** `lane_start.panel_command` must not emit `--variant` for opencode when the installed `opencode --help` does not list it: probe once per process (`opencode --help` output cached), and when the flag is absent either drop the effort silently with one event line «усилие не поддерживается установленным opencode, панель поднимается без него» or (if the owner's canon requires) raise `LaneError` naming the CLI version — pick the drop-with-event behaviour. Test with a fake `opencode` on PATH whose `--help` lacks `--variant` and one that has it.
2. **Brief template and relay agree on commits.** `orchestration/docs/LANE_BRIEF_TEMPLATE.md` §7 currently says «Не коммить, не пушить»; `lane_relay.unpushed_work` refuses to deliver an uncommitted/unpushed lane. Make the template say the truth: «коммит на ветку полосы и `git push -u origin <ветка>` обязательны для сдачи; PR и слияние — координатор». `lane_start` dry-run must WARN when a brief still contains the old forbidden sentence (regex on «не коммить|do not commit»), so old briefs are caught before the lane is raised.
3. **agy reviewer never sees the trust prompt.** Before raising an `agy` panel (worker or reviewer), `lane_start` adds the lane worktree path to `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json` (create the key if missing, never duplicate, preserve other keys and formatting via json load/dump). Test with a temp HOME.
4. **Lane raise refuses an unwritable object store with the exact fix.** In `lane_start` preflight: walk `<repo>/.git/objects/??` dirs (and `.git/refs`, `.git/logs`) and, if any is not writable by the current user, BLOCK with the message «.git не доступен на запись: N путей принадлежат <user>; лечение: sudo chown -R $(id -un): <repo>/.git» before creating any worktree. Test with a temp repo whose one fan-out dir is chmod 555.
5. **`lane.relay_argv` returns a runnable argv.** It must start with `sys.executable` and the absolute path of `lane_relay.py` so `subprocess.Popen(relay_argv(...))` works from any cwd (today it returned `['--lane', …]`). Test: `argv[0] == sys.executable`, `argv[1].endswith('lane_relay.py')`, and `lane.py up` keeps using it (no duplicated prefix).
6. **A durable note for coordinators.** `orchestration/docs/LANE_STARTUP_TRAPS.md` (≤60 lines): the five traps, their tool-level fix, and how to verify each (`--dry-run` shows the effort probe result and the .git check).

## Navigation ladder
`ripwire . --for="<english question>"` → `codegraph callers|impact <symbol>` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_start.py`, `orchestration/lane.py`, `orchestration/lane_relay.py` (only if item 2 needs a shared regex), `orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `orchestration/docs/LANE_STARTUP_TRAPS.md` (new), `orchestration/tests/test_lane_start*.py`, `orchestration/tests/test_lane.py`, new test files, `manifest.yaml` (sha lines only) |
| **Forbidden** | `roster.yaml`, `install/**`, `hooks/**`, everything outside `orchestration/` except `manifest.yaml`; root `GATES.md`; no changes to panel commands of existing models beyond the effort probe |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | the pytest command above | ≥ 435 passed + your new tests, same single pre-existing failure only |
| G2 | mutation per item 1, 3, 4, 5: disable the new check → its test red; restore → green | four red/green pairs in LEDGER |
| G3 | `python3 orchestration/lane.py up --name probe --brief orchestration/briefs/BRIEF_lane-startup-hardening.md --worker glm-flash --effort low --dry-run --repo <home>/Dev/Hollywool-BITRIX` | dry-run passes, prints the effort-probe line and «.git на запись: ок» |
| G4 | `CODE_INDEX_FALLBACK=literal rg -n -F 'Не коммить' orchestration/docs/LANE_BRIEF_TEMPLATE.md` | no matches |

## Discipline (verbatim)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass.
> Minimum code, reuse what exists, no abstractions for the future. No renames, no reformatting of neighbours.
> Could not verify → write exactly that. Commit on the lane branch and `git push -u origin <branch>`; no PR, no merge.

## First action: ALIVE
`mkdir -p .agent/artifacts/lane-startup-hardening && date -Is > .agent/artifacts/lane-startup-hardening/ALIVE`
Then `GATES_lane-startup-hardening.md` (one checkbox per Objective item and gate) and `LEDGER.md` in the same folder.

## Result
`.agent/artifacts/lane-startup-hardening/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md` (`## Acceptance attempt 1`, Outcome READY-MERGE, Brief = absolute path of this file, evidence table 1–6, Changed files, `СТОИМОСТЬ:` line, last line `DONE`).
