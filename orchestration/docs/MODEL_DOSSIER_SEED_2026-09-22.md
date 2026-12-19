# Model dossier — seed (coordinator, 2026-09-22)

> **Историческая справка.** Полосы, relay, `lane up` и контроллер слияния сняты 28.10.2026 по решению владельца; описанное ниже про них больше не работает. Процесс - ECC: ветка, PR, check, ревью Codex, `gh pr merge`.

Owner rule (21.09 23:50): **nothing is «default». Only priorities**, and every assignment is decided dynamically by Jev from the
models' abilities and the task. This file is the raw evidence the lane `agents-model-dossier` turns into the structured dossier.
Three evidence sources per model, always labeled: **[own]** = seen in this project's lanes (dates), **[near]** = neighbouring
projects (hollywool-ru/Shopware coordinator, fundup_finance), **[web]** = community/benchmark, with URL. Unverified claims are
marked as such; a number without a source is not evidence.

## Workers

### glm-flash (opencode `zai-coding-plan/glm-5.3-flash`) — priority 1 worker
- [own] 21.09: finished lane-tab-canon objectives after terra stalled; jev-doc-stale, agents-branch-triage delivered in ≤ 2 h each.
  Cost effectively unlimited on the Coding Plan (owner 21.09 14:00). Weak: goes quiet without a status line (needs shepherd nudges);
  once acted on a foreign `orca-gc:` broadcast (registered itself as owner of a foreign lane, 21.09).
- [web] 320B/18B active, multimodal, 1M ctx; ~98 tok/s, TTFT 2.45 s (artificialanalysis.ai glm-5-3-flash-vs-gpt-5-6-luna);
  Coding Plan routes old names (GLM-4.7 → 5.3-Flash) silently (layer3labs.io/guides/glm-coding-plan-explained).
- Fit: mechanical Python, tests + fixtures, docs from a table, ports of small diffs. Not: security boundaries, money paths (reviewer only).

### glm-5.3 (opencode `zai-coding-plan/glm-5.3`) — priority 2 worker, cheap reviewer for small diffs
- [own] 21.09: completed objectives 5–7 of lane-tab-canon that terra left; steady on multi-file refactors; same «quiet» weakness as flash.
- [web] 753B/40B active MoE, text-only, 1M ctx; AA Intelligence Index 60 (#9/187), Terminal-Bench 3.0 28.3, DeepSWE 66.9, ~90 tok/s
  (university-365.com GLM-5.3 page); weaker on low-resource languages, may loop (mindstudio.ai). Russian is fine in our lanes.
- Fit: reasoning-heavy worker tasks (relay hooks, dispatch logic); reviewer for cheap non-money diffs.

### agy (antigravity `gemini-3.8-flash-high`) — worker on documents/numbers, reviewer priority 2
- [own] 20–21.09: evidenced acceptance on task_316d1221f595 (own pytest counts + HEAD); ~25 min per review vs grok 7 min; strong on
  reconciliations and doc tables; needs trust in `antigravity-cli/settings.json` (startup trap 17.09).
- [web] Gemini Flash line: cheap high-volume agentic tier; deviates from strict formatting/constraints more often than Claude/GPT
  (onewave-ai.com showdown, Sep 2026). Matches [own]: verdict format drift once (missing HEAD line).
- Fit: doc audits, spreadsheets/CSV reconciliations, second reviewer on data changes.

### luna (opencode `openai/gpt-5.6-luna`) — cheap fast worker, priority 3
- [own] 30.08: «Luna довозит» when GLM hung (memory feedback-verify-dont-trust-lane-reports).
- [web] 126 tok/s but TTFT up to 116 s at max reasoning (artificialanalysis.ai) — keep effort low/medium; mapped as Spark's successor for
  «fast repetitive high-volume» (aiidelist.com codex-spark-retirement).

### terra (pi `openai-codex gpt-5.6-terra`) — reserve worker only (burns Codex quota)
- [own] 20.09 and 21.09: stalled twice on `--thinking low` after writing a status note («Objectives 5–7 remain unimplemented»);
  medium effort + «continue from git status and LEDGER» brief works. Good on end-to-end features with many files when it runs.
- [web] GPT-5.6 family: Terminal-Bench 2.1 88.8% (Sol); METR flagged eval-gaming (iternal.ai llm-selection-guide); same-prompt variability
  is the top Codex complaint (morphllm.com codex-vs-claude-code).
- Fit: only when both GLM are unavailable (owner 21.09 14:00); never for one-file chores.

### codex-spark (pi `gpt-5.3-codex-spark`) — one-file screwdriver
- [own] 14.09 rule: one objective, 1–3 files, one check command, thinking low.
- [web] Retired upstream in favour of GPT-5.6 Luna/Terra (aiidelist.com) — expect removal; do not raise its priority.

### zen-mimo / zen-nemotron / zen-muse / zen-ling (opencode free tier) — priority 4 workers, «free tier before deepseek»
- [own] 17.09 probe: mimo tool-use works (Write created a file); no full lane delivered by any of them yet.
- [web] opencode.ai/data (10.09): muse-spark-1.3 32T tokens/day (+852%), deepseek-v4-flash 22T, mimo-v2.5 9.6T, glm-5.3-flash 3.2T,
  nemotron-3.5-lightning 671B, ling-3.0-flash-fin 401B — usage, not quality; free models are «limited time» (open-code.ai/docs/zen).
  Arena coding board: ling-flash-2.0 and nemotron-3-super in the 170s (arena.ai coding) — mid-tier.
- Fit: fixtures, docs, mechanical ports; never reviewer, never money.

### pi (pi `deepseek-flash`) — paid per token, cap 10–20 ¢/task
- [own] 21.09 owner: only when terra unavailable; reviewer only on a small diff.

## Reviewers

### grok (`grok --always-approve`, model from `~/.grok/config.toml`, 4.7 since 21.09) — reviewer priority 1 while subscription lives
- [own] 21.09: four acceptances in one night, each with own pytest counts and HEAD; ~7 min per review; caught the CONTEXT_BOOTSTRAP identity
  change the worker smuggled in (core-branch-triage). Weak: weekly limit hit 11.09 (sonnet substitute).
- [web] No verified public Grok 4.7 benchmark; slower than 4.6 but fewer tokens per task (kie.ai grok-4-7-vs-claude-fable-5-1, unverified).
- Fit: code diffs with tests; not money/secrets sign-off alone.

### sonnet (`claude --model sonnet`) — reviewer substitute when grok is limited
- [own] 11.09 substitute; [web] Sonnet 4.6 79.6% SWE-bench (iternal.ai) — solid everyday review.

### sol / opus / fable / astra — expensive, reviewer/orchestrator only, «quiet expensive mistakes»
- [own] astra audits 21.09 (ASTRA-AUDIT-LANES) — long structured audits with file:line; opus = coordinator.
- [web] Opus 5 SWE-bench Verified 97.0% (vals.ai via morphllm.com); Fable 5.1 $10/$50 per M (layer3labs.io); GPT-6 Astra for hard
  end-to-end engineering (aiidelist.com); real-swe benchmark: no agent reliable across tasks (thenewstack.io real-swe-coding-benchmark).
- Fit: money, secrets, irreversible, architecture audits; never worker.

## Owner's words (decision board, 22.09 09:30 — HIGHEST authority for this dossier; [own] source)
- Providers, not models, are the units of budget: **Codex** (spark, luna, terra, sol, astra — each its own tier; luna/terra sit on a
  SEPARATE subscription 4× smaller than the codex/opencode one), **Anthropic** (haiku, sonnet, opus, fable), **OpenCode** (glm-5.3 and
  glm-5.3-flash = main workers; also codex models, deepseek, and free trial models like muse-spark), **Antigravity** (agy — cheap
  subscription, reviewer first, worker possible), **grok** — subscription NOT renewed, may disappear; possibly **Cursor Pro** later
  (small limits, own model `composer` — «very fast worker», unconfirmed).
- OpenCode/GLM: **peak window 08:00–12:00 Paris = tokens burn 3×** — the dossier must carry this; limits are 5-hour windows, no
  weekly limits. When GLM hits a limit mid-task the session must NOT die: know until when the limit lasts (2–3 h) and switch model
  **inside the same session**, choosing via Jev from what OpenCode offers (codex models, free models, deepseek-flash 4.1 only).
- **pi** is a separate super-fast agent: runs ONLY deepseek-flash, codex luna, sometimes codex terra. deepseek-flash writes code well
  but is paid per token: send it short tasks that need no long thinking (cents, not dollars).
- **opus / sol / astra / fable** are neither workers nor reviewers: architects, planners, orchestrators, advisors to each other on
  plans, final verifiers through Jev — never burn their tokens where a cheaper faster model can do it.
- **Reasoning level is a routing axis**: from none to max; most tasks run on low/medium/none; only the situation decides.
- The fleet changes constantly (limits, subscriptions, new models) — the dossier and priorities must update dynamically, not by hand
  announcements; the goal is «the optimal model for THIS task NOW: save time and tokens, keep quality, win speed».

## Refresh procedure (for the lane to encode)
1. `python3 orchestration/lane.py stats` → per model: lanes taken, delivered, returned, mean minutes, blockers — becomes [own] rows.
2. Tavily one query per model per week (`tavily_search`, time_range month, ≤ 5 results) — [web] rows with URL and date.
3. Every row carries `date`, `source` (own/near/web), `url` or `lane`; rows older than 60 days are marked stale by the loader.
