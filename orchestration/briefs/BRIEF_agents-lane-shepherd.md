# BRIEF agents-lane-shepherd

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-lane-shepherd/` · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python only.

## Why (owner, 2026-09-21 morning)
Night 20→21.09: three lanes stood idle 11–13 h. `orchestration/lane_watch.py` only WATCHES and wakes the coordinator, and exits on the first event;
the coordinator's own ad-hoc watcher exited at 22:04 on a stale RESULT and nobody supervised after that. Two idle shapes were never detected:
(a) the opencode agent wrote ПРИНЯЛ and then sat at its prompt doing nothing; (b) the agent had 18 uncommitted files and no commit for 13 h;
(c) a permission dialog («Access external directory /tmp») blocked a panel all night. Owner: «уволить сторожа и нанять получше» — a shepherd that ACTS
without a coordinator, runs as a systemd user timer (pattern: `~/.config/systemd/user/hermes-runtime-watchdog.{service,timer}`), and never exits.

## Objective
_Commit after each._
1. `orchestration/lane_shepherd.py` — one pass (`--once`) over every lane in the Orca lane registry (reuse the registry reader `lane_own.py`/`lane_watch.py` use; do not invent a new store).
   For each lane compute `last_progress` = max(mtime of `.agent/artifacts/*/LEDGER.md`, last commit time on the lane branch, mtime of newest RESULT/VERDICT).
   Skip lanes whose newest artifact is a VERDICT (already reviewed) or whose RESULT is newer than the last commit (delivered; relay owns it).
2. Idle rule: `now - last_progress > --idle-min` (default 30) and no RESULT → `lane.py nudge --lane <name>` with a fixed text («Coordinator shepherd: no commit or ledger
   change for N min — continue the brief, commit after each objective, push, RESULT.md, DONE»). Record `nudges[lane]` in `orchestration/state/lane_shepherd.json` with timestamp.
   Never nudge twice inside `--idle-min`.
3. Escalation rule: two nudges without progress → close the worker panel (`orca-ide terminal close`), re-raise the same lane on the same worktree with the NEXT model of
   the chain `glm-flash → glm-5.3 → pi` (pi = deepseek-flash via pi, the roster's `pi` id; NEVER an OpenRouter model — owner 21.09: OpenRouter is paid for nothing, GLM has near-unlimited quota) (reuse `lane_start.py` functions for the panel and dispatch; the worktree and branch already exist — do NOT `git worktree add`
   again). Before closing a panel with uncommitted files: `git add -A && git commit -m "wip(shepherd): checkpoint before model swap"` on the lane branch
   (Gas Town rule: never kill a worker with unpushed work). Record `attempt` in state. After the chain is exhausted → write
   `.agent/artifacts/<lane>/SHEPHERD_GAVE_UP` and stop touching that lane.
   Borrowed patterns (community, 2026): Gas Town Witness/Deacon (mechanical heartbeat + nudge → handoff → escalate, GUPP «work on the hook must run»),
   OpenAI Symphony (`stall_timeout` → terminate and restart the same task in the same workspace), paperclip #458 (retry limit + backoff, then mark blocked).
4. Dialog rule: panel screen (`orca-ide terminal read`) ends with `Allow once   Allow always   Reject` → send Enter (Allow once) and log it; the same for opencode's
   `Continue  opencode -s <ses>` shell prompt → `opencode -s <ses>` (reuse the resume text lane_watch/relay already know if present).
   Dead-provider rule: screen contains `User not found`, `insufficient credits`, `401`, `429` near the model line, or the context counter (`NNN.NK (N%)`)
   has not changed for two passes while the spinner shows «working» → treat as idle immediately (skip the 30-min wait) and escalate to the next model
   (night 20→21.09: DeepSeek/OpenRouter answered «User not found», GLM flash spun 11 h at 68.0K).
5. Cold-start sweep: the first pass after the timer starts (state file absent or older than 30 min) evaluates every lane immediately, so a reboot or a
   dead coordinator frees stuck lanes within one tick (Gas Town #1255).
6. Systemd: `orchestration/systemd/lane-shepherd.service` (Type=oneshot, ExecStart `python3 <repo>/orchestration/lane_shepherd.py --once`) + `lane-shepherd.timer`
   (`OnUnitActiveSec=10min`, `OnBootSec=2min`) + `orchestration/systemd/install_shepherd.sh` that copies both into `~/.config/systemd/user/`, `daemon-reload`, `enable --now`.
   Do NOT run the install script yourself — the coordinator installs. Every pass appends one line per lane to `orchestration/state/lane_shepherd.log`
   (`<iso> <lane> <state:working|idle|nudged|escalated|delivered|reviewed|gave_up> <detail>`); `lane_shepherd.py --report` prints the last state per lane (the morning report).
7. Tests in `orchestration/tests/test_lane_shepherd.py` with a fake registry + fake `orca-ide` (subprocess stub) — each states the bug it catches:
   (a) idle 31 min → one nudge; 5 min later → no second nudge (catches «nudge storm»); (b) progress after nudge resets the counter (catches «escalate a working agent»);
   (c) two idle windows → escalation to glm-5.3, third → pi, fourth → GAVE_UP file and no more actions (catches «infinite restarts»);
   (d) RESULT newer than commit → no nudge (catches «nudge a delivered lane»); (e) stale RESULT older than the lane's first commit is ignored (catches the 22:04 false event);
   (f) permission-dialog screen → Enter sent once (catches «panel blocked all night»).

## Owner rule 21.09 09:20 (applies to every objective above)
Panels are ALWAYS visible: the shepherd acts only on `worker_handle` / `reviewer_handle` from the lane registry (tabs «Полосы …», 2×2 — see
`BRIEF_agents-lane-tab-canon.md`); it never creates a background panel. Idle → the nudge goes to the REVIEWER panel («your worker is idle N min, poke it»),
not to the worker (subordination: coordinator ↔ reviewer ↔ worker). Model limit / dead provider → switch the model INSIDE the same panel (opencode: `/models`;
the terra/deepseek TUI: `/model`), never close the session; a session is restarted only when the panel process is dead. Escalation chain stays
glm-flash → glm-5.3 → terra/deepseek, executed as in-panel model switches.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_shepherd.py` (new), `orchestration/systemd/**` (new), `orchestration/tests/test_lane_shepherd.py`, one `lane.py` subcommand `shepherd` that calls `lane_shepherd.main(argv)` |
| **Forbidden** | `lane_start.py`, `lane_relay.py`, `lane_watch.py`, `jev/**`, `acceptance_check.py`, `manifest.yaml` sha lines, ssh/prod, installing the timer |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = current + yours (state both) |
| G2 | `ruff check orchestration` | clean (or pre-existing findings unchanged by you) |
| G3 | `python3 orchestration/lane_shepherd.py --once --dry-run` against the LIVE registry | prints one line per real lane with its computed state, sends nothing |
| G4 | mutation pair: make the idle rule ignore `nudges[lane]` → test (a) red; restore → green | both outputs recorded |
| G5 | `systemd-analyze verify orchestration/systemd/lane-shepherd.service orchestration/systemd/lane-shepherd.timer` | no errors |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never send anything to a live panel outside `--dry-run` tests.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` are REQUIRED for delivery (the relay
> refuses unpushed work). Do NOT open a PR and do NOT merge — acceptance and merge belong to the coordinator.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-lane-shepherd && date -Is > .agent/artifacts/agents-lane-shepherd/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-lane-shepherd/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-lane-shepherd/GATES_agents-lane-shepherd.md`: one checkbox per Objective item and per gate row, each with the exact
command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break it → red, restore → green) and
record both outputs in `.agent/artifacts/agents-lane-shepherd/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-lane-shepherd/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-lane-shepherd.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE to the coordinator (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
