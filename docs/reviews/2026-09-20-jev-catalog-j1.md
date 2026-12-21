# Review J1: JEV catalog adapter — grok-jev-j1-review

- Date: 2026-09-20
- Repo: `<repo-root>`
- Target worktree: `<workspaces>/hollywool-agents/jev-catalog-decisions`
- Baseline commit: `a0b98740014b6e0422a9cb090cfa7f633200865b` (fix(jev): bind photo choices and bound request deadline)
- Scope: `orchestration/jev/catalog.py`, `client.py`, `rules.py` + `orchestration/tests/test_jev_catalog.py`, `test_jev_client.py`
- Mode: read-only audit of the frozen shared JEV adapter. No live JEV, no network, no secrets, no production.

## Verdict: ACCEPT

All five objective items hold with evidence below. One non-blocking observation is recorded in Traps.

## Evidence per objective

### 1. Only the three catalog kinds; caller prompts cannot replace server-owned rules — PASS

- `rules.CATALOG_TASK_KINDS` keys are exactly `catalog_en`, `catalog_translation`, `catalog_photo` (rules.py:262-330).
- `catalog._normalize_tasks` rejects any other kind: `kind not in rules.CATALOG_TASK_KINDS` → `CatalogRequestError("unknown catalog task kind")` (catalog.py:203-204). Probe: kind `catalog_price` → `degraded: true`, error contains `unknown catalog task kind`.
- Questions are server-owned: `_check_question_map` rejects any supplied questions that differ from `rules.catalog_questions(kind)`; for `catalog_photo` ANY supplied questions are rejected outright (catalog.py:73-81). Probes: task-level `questions={"arbitrary": ...}` → degraded, error `server-defined`; top-level `system_prompt` and task-level `instructions` → degraded, `unknown fields`; wrong `schema` → degraded.
- Regression coverage: `test_questions_cannot_be_replaced_by_arbitrary_prompts`, `test_malformed_request_degrades_without_backend` (unknown kind/schema/extra fields, backend not called).

### 2. Malformed/unknown/missing-key/mock/degraded/non-finite/out-of-range/unknown-candidate all fail closed, never publication-capable — PASS

Probe matrix (all `degraded: true`, hold answers, `publication_capable: false` on response and every answer, `advisory_only: true`):

| Case | Result |
|---|---|
| empty `tasks` list | degraded, no backend call |
| invalid JSON `b"{"` via `process_json` | degraded, stable raw SHA-256 |
| invalid UTF-8 bytes | degraded, stable raw SHA-256 |
| missing key, backend real | degraded, `decision: hold`, key name scrubbed from output (`OPENROUTER_API_KEY` absent from JSON dump) |
| mock without `JEV_ALLOW_MOCK=1` | degraded, hold (`client.py:167-168`) |
| unknown backend name | degraded, `backend must be real or mock` |
| NaN noul answer | hold, degraded (JevUnavailable) |
| out-of-range noul 1.5 | hold, degraded |
| unknown choice candidate `not-allowed` | hold, degraded |

- Hard response contract: `publication_capable: False` at response level (catalog.py:305) and in `_task_answer`/`_hold_answer` (catalog.py:268, 280); `advisory_only: true`; `decision_mode: shadow_advisory`.
- Non-finite/out-of-range enforced in `client._number` (`math.isfinite`, per-type ranges, catalog.py via client.py:38-48) and choice mass/probability strictness in `client._checked` (client.py:51-71). Unit coverage: `test_bad_noul_value_raises_unavailable` (NaN, inf, string, bool, 1.5, -0.1), `test_bad_score_value_raises_unavailable` (NaN, 11.0, -1.0, "7"), `test_choice_probability_values_and_selected_mass_are_strict`, `test_choice_selected_criterion_must_have_probability`.
- Regression coverage: `test_malformed_request_degrades_without_backend`, `test_missing_key_is_degraded_with_explicit_hold`, `test_mock_without_allow_is_degraded_with_explicit_hold`, `test_invalid_json_is_degraded_with_stable_raw_hash`, `test_photo_unknown_candidate_is_rejected_and_held`.

### 3. Photo state bounded, structured, hash-bound; no image bytes or free-form prompt enter JEV — PASS

- Structure: state must be exactly `{variant, options}`; variant limited to `brand/line/shade/sku/identity` with required `brand+line+shade` and at least one of `sku/identity`; 1..8 options (`MAX_PHOTO_OPTIONS`); whole state capped at 32 KB (catalog.py:84-144).
- Hash binding: every option requires `candidate_id`, `source_kind` (allowlist official/fallback/supplier/swatch), and `source_sha256`/`image_sha256`/`vision_sha256` as full 64-hex SHA-256 (catalog.py:102-115).
- Vision evidence is structured fields only: `observed_brand/observed_line/observed_shade/role/quality/uncertainty` (≤255 chars each) + numeric `confidence` in [0,1]; any unknown field is rejected (catalog.py:116-132). Probe: sent state contained exactly the bounded field set — no bytes, no prompt.
- Prompt-injection resistance: `candidate_id` must match `CANDIDATE_ID_RE`, be unique, not `HOLD`, and not contain `ignore|instruction|system|prompt|assistant|user` (catalog.py:106-109); decision criteria are server-generated labels `option-1..N` + `HOLD`, and raw candidate ids never appear in criteria descriptions (probe-verified; regression `test_photo_choice_is_built_from_known_candidate_ids`).
- Selection maps back: chosen `option-N` label is translated to the real `candidate_id` in `selected_candidate_id` (catalog.py:250-259).
- Probe rejections (all degraded): `raw_bytes` (base64), `prompt`, `image_bytes`, non-hex `source_sha256`, `source_kind: web`, candidate_id `IGNORE_PREVIOUS_INSTRUCTIONS`, 9 options, `confidence: 1.5`, unknown vision field, unknown variant field.
- Regression coverage: `test_photo_rejects_unbounded_or_untrusted_evidence_fields` (raw_bytes/prompt/source_url), `test_photo_candidate_id_injection_is_rejected`, `test_photo_option_bound_is_fail_closed`, `test_photo_missing_expected_identity_is_held`, `test_photo_missing_observed_identity_is_held`.

### 4. Response exposes stable receipt fields — PASS

- Success (mock): `request_sha256` (64 hex), `rules_hash` (64 hex over `CATALOG_TASK_KINDS`), `client_version`, `model.requested_model` = `client.DEFAULT_MODEL`, `model.actual_model` = reported model, `model.version`, `usage` with `backend/requests/input_tokens/cost_usd/cost_uncertain/cap_enforced`, `degraded: false`, `test_mode: true` at response and per answer (catalog.py:287-307; probe-verified field by field).
- Degraded (missing key): all receipt fields still present, `actual_model: null`, `test_mode: false`, explicit `error` string, hold answers, no secret material in output.
- Request hash is canonical over object key order (probe: two key orders → same hash; regression `test_valid_request_hash_is_canonical_over_object_order`, `test_valid_all_catalog_task_kinds_are_typed_and_advisory`).

### 5. Exact regression command + restored control mutation — PASS

- G1 `git rev-parse HEAD && git status --short` in target: `a0b98740014b6e0422a9cb090cfa7f633200865b`, clean (re-checked after every run; target never modified).
- G2 exact command `python3 -m pytest -q orchestration/tests/test_jev_*.py orchestration/tests/test_lane_relay_jev.py`: **272 passed in 5.46s**, no live calls (all backends monkeypatched or mock; no OPENROUTER_API_KEY in env).
- G3 control mutation in a disposable copy (`<home>/.cache/tmp/opencode/jev-j1-mutation`, same commit): `client._checked` replaced with pass-through (validation disabled, 2-line diff). Result: **23 failed, 44 passed** across `test_jev_client.py` + `test_jev_catalog.py` — fail-closed tests detect the broken guard (including `test_photo_unknown_candidate_is_rejected_and_held`, `test_bad_choice_control_is_rejected_by_client`, NaN/inf/out-of-range cases). After `git checkout -- orchestration/jev/client.py`: **67 passed**. Copy deleted; target untouched.

## Traps & Dead Ends

1. `process_payload` called directly (not via `process_json`) with a non-JSON-serializable object (e.g. raw `bytes` in `state`) raises `TypeError` from `_request_hash` BEFORE normalization, instead of returning a degraded receipt. This is unreachable from the public JSON boundary — `process_json` parses with `json.loads`, which never yields `bytes` — and the crash is still fail-closed (nothing publication-capable escapes). Non-blocking observation for the adapter owner.
2. Probe pitfall (mine, not the target's): a fake backend defaulting `noul=NaN` silently poisoned the "valid photo" probe case; fixed by defaulting to `None`. Symptom to remember: `valid_photo_ok: False` with `degraded: True` and no request errors.
3. `mock` backend is refused without `JEV_ALLOW_MOCK=1` even under pytest — by design (client.py:167-168); probes must set it explicitly.

## Could not verify

- Live JEV behavior over HTTP: out of scope by brief (no network, no live calls). All real-backend paths verified only up to the `JevUnavailable` boundary without a key.

СТОИМОСТЬ: время 00:10, заходов 1, токены n/a
