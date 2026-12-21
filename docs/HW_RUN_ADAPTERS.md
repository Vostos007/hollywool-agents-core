# hw-run: программы и проверка результата

[Основной документ](HW_RUN_NATIVE.md). [Имена и модели](HW_RUN_MODELS.md).

## Agent → program → model → levels

Текущие имена, модели и алиасы находятся в [HW_RUN_MODELS.md](HW_RUN_MODELS.md).
Источники уровней ниже сохранены как сведения проверки 28.10. Новые модели требуют отдельной проверки усилия.

Sources of the level data:

- **pi levels.** `pi-ai/dist/models.js` (SHA256 `de632303…bb19`),
  `getSupportedThinkingLevels`: a level is supported unless its `thinkingLevelMap` entry is
  `null`; `xhigh` and `max` need a non-null entry. `clampThinkingLevel` silently moves an
  unsupported level up, so the roster lists the levels explicitly. Only levels whose provider
  token equals the level are listed; aliases (`minimal` → `low`) and `off` are left out, so the
  receipt never names one level while the provider got another. Catalogs, package
  `@earendil-works/pi-coding-agent/node_modules/@earendil-works/pi-ai/dist/providers/data/`:
  `openai-codex.json` (`533e0ddd7d21…8ad`; gpt-5.6-terra, gpt-6-luna), `zai-coding-cn.json`
  (`cc9e0768e726…b78`; glm-5.3-flash: low/high/max, medium null), `deepseek.json`
  (`10a296fb3e89…ccdc`; deepseek-flash: low/high/max, medium null).
  `gpt-6.1-terra` (500K context, all levels) is not in the package catalog; it is in
  `~/.pi/agent/models-store.json` (SHA256 `e722af4e5cec…8f53`, written by `pi update --models`).
  Reverify on a pi or catalog upgrade.
- **cursor-agent ids.** `cursor-agent --list-models` (28.10, 274 lines, SHA256 `fbb7bf05…2d13`).
- **agy ids.** `agy models` (28.10).
- **opencode2 variants.** `opencode2 run --help`: `--model provider/model#variant`. The levels of
  each model are `reasoning_options` in `~/.cache/opencode/models.json`: glm-5.3, glm-5.3-flash and
  deepseek-v4.1-flash-free list `effort: low, high, max` (no `medium`). The variant the session ran
  with is `info.model.variant` of `opencode2 session export` (live 28.10: `#low` and `#max` came back
  as `low` and `max`).

## Runtime proof per program

A successful run is compared with the request before it counts as `ok`; an unconfirmed model or
level is `failed` (the answer stays in the receipt), never a silent pass:

- **pi**: `message_end.model` must equal `resolved_model_id` (`model_mismatch`, or `model_unverified`
  when absent or not a string), then `thinkingLevel` must equal the token.
- **agy**: `--output-format json` has no model field, so the exact model id (which includes the level)
  must be found in agy's own conversation metadata tables; the level is the roster level whose id was
  found (`observed_effort`; another level is `effort_mismatch`, several is `effort_unverified`) (`gen_metadata`, `executor_metadata`;
  a quoted name in `steps` does not count). Missing, unreadable or foreign: `model_unverified`.
  This check is mandatory. Exact `hw-review` runs require generation records in the current
  conversation's private overlay; every row in the two metadata tables must identify one
  known model and all rows must agree. The runner records only the matched IDs and session,
  not conversation contents or the base store.
- **cursor-agent**: `observed_effort` is the roster level whose id has the display name that `init.model`
  reports (read through `--list-models`, so a medium with no level word in its name still resolves);
  none or several is `effort_unverified`.
- **opencode2**: see its section.
- A proof that cannot be read or has an unexpected shape (non-string `init.model`, broken database)
  is a terminal `model_unverified` receipt with `runtime_proof.error`, never a crash.

## cursor-agent

Argv (implementation): `-p --output-format stream-json --yolo --trust --approve-mcps --sandbox disabled
--workspace <cwd> --model <id> PROMPT`; `<cwd>` is the task `--workdir`, or the caller's current
directory when none is given (28.10; `_workspace` only if that directory is gone). The flags are not live-run yet (**не проверено**); they
are taken from `cursor-agent --help` of 28.10.

The first event `{"type":"system","subtype":"init","model":…}` is runtime data and becomes
`reported_model`; the last `result` event is the answer. After a successful run hw-run runs
`cursor-agent --list-models`, takes the display name of the resolved id and compares it with
`init.model` after removing invisible characters, `(current)`, context tokens (`256K`, `1M`) and
repeated spaces. The two must then be **equal** (containment would accept a `High` run for a
medium request). A difference is `model_mismatch`, a missing catalog line is `model_unverified`;
both make the job `failed` and keep the output. Live-checked only for
`grok-4.7-low` (`Grok 4.7  Low` against `Grok 4.7 256K Low`); the other rows are **не проверено**.

If cursor still prints "Do you trust the contents of this directory?" and exits 1, hw-run reports
`reason: workspace_untrusted` with a hint that names the folder it ran in; the owner runs
`cursor-agent` interactively in that folder once and confirms.

## opencode2

`opencode2 run --auto --format json -m provider/model[#variant]` with the default agent. In review the
command gets `--standalone` (owner 30.11): a private server inside the sandbox, where implementation
joins the shared background service; the proof export follows the same server. After the
run, `session export` must show the requested model and the requested variant, otherwise
`model_mismatch`, `effort_mismatch`, or `model_unverified` when the export cannot be read.
For exact `hw-review` runs, `info.id` and the exported message session IDs must match stdout.
Every assistant message must report a provider and model. The session default does not prove a
model ran. The runner exports the native observations before cleaning up its overlay. The
standalone path is covered by offline CLI tests; the deployed OpenCode format is **не проверено** live.

## School text by default: `ecc` (previously ub-mode)

Owner 28.10: hw-run worked through the skill https://github.com/unclebob/ub-mode by default.
The default school is `ecc` (docs/HW_RUN_PRESETS.md): `--school` picks one of
`ecc`, `ub`, `matt`, `poteto`, and `--preset` is the old name of the flag.
`tools/hw-run/skills/ub-mode/SKILL.md` is the vendored copy (commit `57a8bdd`, 25.10.2026, SHA256
`4120873d…3202`; manifest entry `ub-mode`, kind vendor; the repository has no LICENSE file); its
text goes into the prompt only with `--school ub`. `tools/hw-run/skills/ecc-mode/SKILL.md` (own,
manifest entry `ecc-mode`, about 1.3 KB) is a short order of work by the shared ECC canon and goes
with every task that names no school.

- **Every program, pi included,** gets the school text as a preamble of the prompt. pi's `--skill`
  puts only the description and the path into its prompt (the body is read only if the model
  chooses to), so it is not used. Other programs' skill lists are too long for ub-mode to be seen
  (cursor "382 omitted", agy "97 excluded", about 570 skills).

Every program also gets one priority line: "Правила проекта (его AGENTS.md/CLAUDE.md, если есть)
старше этого скилла; в частности, никаких прямых push в main — только ветка и PR; лог действий — в
ответе." The preamble starts with a plain word, never `-` or `@`. A missing or changed skill file
is a warning; the job runs (without the preamble when the file is missing). The size limit
(`MAX_FINAL_PROMPT_BYTES`, 125 000, below the 128 KiB argument cap) applies to the final string.
`request.json` keeps the task as given, `skills` (the school skill id, for example
`["ub-mode@57a8bdd"]`), `school` and `skill_delivery` (`prompt_preamble`). Whether a model follows
the school is not checked by hw-run.
