# BRIEF agents-visible-panels-enforcement

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-visible-panels-enforcement/` · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python only.
Depends on: `agents-lane-tab-canon` merged (it gives `lane_tabs.py`, `worker_handle`/`reviewer_handle` in the registry).

## Why (owner, 2026-09-21 10:10)
«Не только в этой сессии, а постоянно: найти все места, где инструкции допускают скрытые панели, и закрыть их. Всё на виду, я контролирую всех воркеров
и проверяющих.» Audit with sources: `orchestration/docs/AUDIT_hidden-panels-2026-09-21.md` (READ IT FIRST; letters A–I below refer to its table).
Rule must hold by mechanics (hooks + post-checks), not by text. Text is aligned last.

## Objective
_Commit after each._
0. **FIRST: live defects of the merged tab-canon `lane up` (coordinator, 21.09 12:15, seen on this very lane).** (a) solved by coordinator 12:00 (keep as the test case): the worker pane is closed by `terminal_gc.py` from the `orca-terminal-gc.timer`
   (Orca dispatch says «Terminal closed by operator request» 2 s after the gc run) — an agent pane in the coordinator checkout is an «orphan» for the
   old gc. The timer is STOPPED until this lane merges (temporary record `orchestration/state/temporary_overrides.json`, until 23.09); objective 5 must
   make gc keep panes whose handle is a registry `worker_handle`/`reviewer_handle`, then re-enable the timer in the RESULT. Old text: the WORKER pane disappeared within a minute — it is absent from `orca terminal list`; the reviewer pane stayed. Find who
   closed it (relay? `terminal_gc`? Orca supervision `worker-start` without `--worktree`? the pane's own `sh -c` exiting?) and fix the cause, not the symptom.
   (b) `lane status` says «ack релея не привязан: reviewer='term_3227…', ожидается 'grok'» — the relay ack compares the reviewer HANDLE with the reviewer MODEL id;
   fix the comparison (registry has both `reviewer` and `reviewer_handle`). (c) live layouts report every tab title as `Terminal` even when created with
   `--title "Полосы …"`, so `find_slot` never reuses a tab and each lane opens a new one; detect the lane tab by a registry `tab_id` (or pane titles), not by title.
   (d) two live fixes were already committed by the coordinator (`prev-rev` tabId key, `prev-rev`/next worker-start without --worktree) — keep them, add tests
   from recorded live JSON. Verify with a probe lane: `lane up --name probe-canon …` from the coordinator checkout must leave worker+reviewer alive in ONE tab for
   5 minutes; then `lane close --lane probe-canon --force-dirty`. This objective is allowed to open live panels (the only one).
1. **Hook parity through ONE home (E; owner 21.09: «через симлинки, в одном месте, чтобы все знали»).** The canon's single hooks home is
   `~/.agents/hooks/` (already holds `deny-dangerous.sh`). Symlink `~/.agents/hooks/no_hidden_agents.py` and `~/.agents/hooks/worker_lane_contract.py`
   → `${AGENTS_HOME}/hooks/<same>` (one checkout; today Claude's settings point at TWO checkouts: `hollywool-agents-main-tools/hooks`
   and an old repository checkout — replace both with the `~/.agents/hooks/` path). Wire that single path in every CLI config: Claude
   `~/.claude/settings.json`, Codex `~/.codex/hooks.json`, opencode `<home>/.config/orca/opencode-hooks/shared`, pi (find its hook mechanism; if none,
   say so). `orchestration/systemd/check_hook_parity.py --report`: per CLI «wired via ~/.agents/hooks» / «missing» / «points at a copy», exit 1 on any
   non-wired. Do NOT edit the hooks' logic here.
2. **Layout post-check (A, B, D).** `lane_tabs.assert_attached(orca, handles)` after every `create`/`split`/`worker-start`: each handle must be inside
   `visualLayouts[].root.tabs[].panes` of `orca terminal list --include-visual-layouts --json`; a detached handle → `orca terminal close` + `LaneError`
   («панель вне раскладки: <handle> — полоса не поднята»). Wire it into `lane_start.create_lane` and the `worker-start` path.
3. **Override ledger (F).** Both hooks, when bypassed via `ALLOW_HEADLESS_AGENT=1` or `ALLOW_LANE_WITHOUT_CONTRACT=1`, append one line
   `<iso> <cli> <cwd> <command[:200]>` to `orchestration/state/overrides.log` before allowing; `lane_shepherd.py --report` (if merged) or a new
   `orchestration/overrides_report.py` prints the log for the owner. Bypass without a log line must be impossible (test).
4. **Model allowlist (G).** `worker_lane_contract.py`: the agent command in `--command` must name a model/provider present in `roster.yaml` (`LAUNCH`
   table ids or their command strings); `openrouter/` anywhere in the command → block with text «OpenRouter запрещён (владелец 21.09)».
5. **GC semantics (H, 7).** `lane.py gc` / `terminal_gc.py`: an agent panel (title matches `OC |`, `π -`, `grok`, `agy`, `codex`) whose handle is NOT inside a
   tab titled `Полосы …` is reported as `НАРУШЕНИЕ: панель вне вкладки полос` (not «сирота») and closed with `--apply`; coordinator panels and plain
   shells are untouched. Test with a recorded layout containing one detached agent panel and one attached. Also (21.09 11:20): the gc
   «владелец не записан» line is delivered to EVERY panel of the checkout, and worker agents acted on it (one registered itself as owner of a foreign
   Shopware lane, another was stopped by Jev). gc must address only the recorded owner panel or, without an owner, only panels titled like a coordinator
   (never a lane worker/reviewer pane from `lane_tabs`); test: layout with 4 lane panes + 1 coordinator → exactly one `terminal send`.
6. **Texts in ONE source (I).** Skills: `~/.agents/skills/orchestration` is already the single source (`.claude`/`.codex` are symlinks) — edit ONLY it
   (SKILL.md, references/lane-lifecycle.md, references/roster.md): «background handle = failure, never a mode; pair worker+reviewer in the 2×2 tab to the
   right; `--worktree active --focus` + split; assert attached». Same for `~/.agents/skills/orca-cli` Terminals section. Delete stray copies
   (`SKILL.md.bak_*`, `.before-decomposition-*`) — name each as `УДАЛЕНО: <path> — устаревшая копия` in the commit. Rule text: TruthSource
   `policies/common/docs/lanes.md` gains one paragraph «Видимость панелей» (rule above + «обход только ALLOW_*=1 со строкой в overrides.log») and
   `policies/common/docs/hooks.md` lists the two hooks with their single home `~/.agents/hooks/`; do it on branch `policy/visible-panels` in
   `<home>/Dev/TruthSource`, run `scripts/refresh.py` then `scripts/validate.py`, push the BRANCH only and open the PR (owner 21.09 authorised the
   branch push from this server for this rule; `main` stays untouched, the server keeps pulling it by timer). Adapters/CLAUDE.md are generated — never
   edit them by hand.
7. Tests in `orchestration/tests/test_visible_panels.py` — each states the bug it catches: (a) detached handle → close + LaneError («visible one, working
   four»); (b) bypass env without log line → impossible (the hook writes first, then allows); (c) `openrouter/z-ai/glm` in `--command` → blocked
   («paid provider by accident»); (d) gc: detached agent panel → НАРУШЕНИЕ, attached → keep («gc treats violation as orphan»); (e) parity report with one CLI
   missing → exit 1 («hook wired only in Claude»).
8. **No-approval launch (owner 21.09 10:30).** `worker_lane_contract.py`: when a brief or a `--command` names a reviewer/worker launcher, the command must
   equal the `LAUNCH` string for that id (incl. `--dangerously-skip-permissions` for agy, `--always-approve` for grok, `--dangerously-bypass-approvals-and-sandbox`
   for codex, `--auto` for opencode); a bare launcher → block with text «агент без режима без подтверждений остановится и будет ждать владельца». Test (f):
   brief with bare `agy` → blocked; with the LAUNCH string → passes.
9. **Temporary records expire by themselves (owner 21.09 11:00).** Incident: `orchestration/state/worker_limits.json` held `"terra": "2026-09-27T00:00:00+02:00"`
   written by hand on 20.09 09:21 with no author/reason; Jev refused terra while four terra panels were running at 0 % quota. Rule: every entry in
   `orchestration/state/*.json` that switches behaviour off (`worker_limits.json`, any `disabled`/`skip`/`override` map) is an object
   `{"until": <iso>, "reason": <text>, "set_by": <agent or owner>, "verify": <how to see the cause is gone>}`; a bare string value is rejected by
   `jev/dispatch._limits` with text «временная запись без until/reason/set_by — удалите или оформите» (test). `lane_shepherd.py --once` drops entries whose
   `until` passed AND entries whose model shows a live working status line in any registered panel (probe = cause gone), logging `LIMIT_CLEARED <id> <why>`;
   `--report` lists every active temporary record with its reason and remaining time. Migrate the existing file (luna, sol) to the object form with
   `reason: "ChatGPT weekly quota, set by hand 20.09"`.
10. **Blockers travel, they do not sit (owner 21.09 13:55: «воркер и проверяющий умеют друг с другом без меня?»).** Observed: the worker wrote
   «probe blocked by missing Run» only on its screen and in LEDGER; the reviewer's watcher waited for RESULT only; the coordinator found it by reading
   screens. Fix in the templates: `lane_start` worker brief gets a fixed paragraph «any blocker → `orca-ide terminal send --terminal <reviewer_handle>
   --enter --text 'BLOCKER <lane>: …'` within the same minute; never wait silently»; `lane_relay.reviewer_brief` gets «react to BLOCKER lines in your pane and to
   the word BLOCKED in the worker LEDGER; resolve from the brief/repo yourself, forward to the coordinator only decisions». Both handles are in the registry
   (`worker_handle`, `reviewer_handle`) — substitute the real values, no placeholders. Test: rendered worker brief contains the reviewer handle; rendered
   reviewer brief contains the worker handle (catches «agents talk only via the coordinator»).

## Boundaries
| | |
|---|---|
| **Your files** | `~/.agents/hooks/*` symlinks, `hooks/no_hidden_agents.py`, `hooks/worker_lane_contract.py` (log line + allowlist only), `orchestration/lane_tabs.py` (assert), `orchestration/lane_start.py`, `orchestration/lane_relay.py` (ack comparison only), `orchestration/terminal_gc.py`, `orchestration/lane.py` (gc text), `orchestration/systemd/check_hook_parity.py`, `orchestration/overrides_report.py`, `orchestration/jev/dispatch.py` (`_limits` validation only), `orchestration/lane_shepherd.py` (if merged; else note it), `orchestration/state/worker_limits.json` (migration), the CLI hook config files listed in objective 1, the skill texts listed in objective 6, tests |
| **Forbidden** | `jev/**` except `dispatch._limits`, `acceptance_check.py`, `lane_relay.py`, `lane_scope.sh`, TruthSource `main` and `adapters/` (only the branch + policies/ per objective 6), `manifest.yaml` sha lines, ssh/prod, opening any live panel |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = current + yours (state both) |
| G2 | `ruff check orchestration hooks` | clean (or pre-existing findings unchanged by you) |
| G3 | `python3 orchestration/systemd/check_hook_parity.py --report` | every CLI «wired» (or pi «no hook mechanism» stated) |
| G4 | live negative control, read-only: `ALLOW_HEADLESS_AGENT=1 orca terminal create --help` under the hook → one line appended to `overrides.log`; then delete that test line and say so | recorded |
| G5 | mutation pair: remove the log write from the bypass path → test (b) red; restore → green | both outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never open a live Orca agent panel.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-visible-panels-enforcement && date -Is > .agent/artifacts/agents-visible-panels-enforcement/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-visible-panels-enforcement/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-visible-panels-enforcement/GATES_agents-visible-panels-enforcement.md`: one checkbox per Objective item and per gate row,
each with the exact command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break it → red, restore → green) and
record both outputs in `.agent/artifacts/agents-visible-panels-enforcement/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-visible-panels-enforcement/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-visible-panels-enforcement.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE to the coordinator (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
