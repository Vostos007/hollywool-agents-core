# Claude question detection follow-up to PR353

Base/runtime: c621999b52dc8633bc144ef8b36aa1514614ad8d. Existing branch
feat/scanner-patch1-1013, same cloud code owner. GitHub PR API confirmed the base
HEAD before edits; local tree was clean. Git CLI HTTPS authentication is absent;
no credentials/grants were created. Server runtime/processes were not accessed,
stopped or updated. The cloud executor and filesystem remain usable despite a
parent-reported environment-disconnect notification.

## Official evidence checked on 2026-10-14

[Anthropic hooks reference](https://code.claude.com/docs/en/hooks#tools-that-require-user-interaction)
documents AskUserQuestion input/answers and PreToolUse.updatedInput. Its
Notification section distinguishes permission_prompt, idle_prompt and MCP
elicitation notifications; these are not interchangeable question identities.
Hook event input includes session/tool-call context. Orca agentWait is Orca's
existing normalization, not an Anthropic field. No hooks or settings were
installed or changed here.

[Anthropic Agent SDK user input](https://code.claude.com/docs/en/agent-sdk/user-input#handle-clarifying-questions)
documents canUseTool receiving AskUserQuestion, questions/options/multiSelect,
and returning answers keyed by question text, with original questions retained.
Custom text is supported as an answer value. These are supported host integration
paths; the documentation does not establish a stable terminal-rendering grammar.

## Detector changes and limits

The caller supplied the observed menu (codex-rescue Recommended, /codex:review,
Type something); it is a regression fixture, not an official terminal capture or
wire contract. claude_question.py recognizes a complete bounded menu at the end
of an observation, including observed inline/multiline prefixes and ANSI. It
requires 2–4 contiguous numbered choices, the observed free-text row, and a
recommendation/tool marker/visible selector. Quotes, code samples, historical
headings, malformed lists and menus followed by later activity are excluded.

This fallback is possible_question_menu / question / hard_attention=false /
ambiguous=true. Existing verified agentWait or inbox question/decision_gate
retains priority. nativeState=waiting alone supplies no question identity.
A read error/backoff leaves terminal coverage unknown/backoff while preserving
independent verified agentWait attention; explicit identity-change errors do not
promote stale metadata. This does not claim any particular live pane was missed.

Only menu hashes and an observed episode counter enter source checkpoints.
Selection repaint/repeated polls preserve effect identity. New question content,
an observed clear followed by the same menu, or a changed known wait-since value
creates a distinct question. A prompt-text→hook upgrade with the same since
retains the current question/effect. Screen detection uses the current snapshot,
not a historical menu retained above newer work. No raw question/option text is
added to stdout/outbox. The minimal envelope, replay budgets, reader dedup and
producer/reader receipt separation are unchanged. Detection/clear is never a
resolved/action receipt. Finite retained observations cannot prove freshness of
an identical menu that disappears/reappears entirely between polls; fallback is
not authority to act or a substitute for tool_use_id.

## Supported answering boundary — separate from detection

There is no new answer sender in this change. The existing interactive TTY has
not been shown to expose the documented SDK/permission-host callback. Official
SDK callbacks or PreToolUse updatedInput can answer a pending AskUserQuestion in
an application that already owns that integration. They do not document a way
to attach an answer RPC to an arbitrary already-running interactive pane.
Terminal keystroke emulation is not being substituted for that API.

For a future authorized host integration: bind decision to verified session_id,
tool_use_id and original-questions fingerprint; verify current ownership/question
again before delivery. Root/dot chooses only within the delegated task scope,
records actor=dot and its real decision reference outside untrusted source text,
and returns selected labels or its own free text. Recommended is a UI suggestion,
not authorization. Other tools must continue through existing permission handling;
no always-allow rule, new grant or blanket allow fallback is appropriate.
Record real acceptance/action evidence; unknown outcomes reconcile the same
logical answer instead of blindly resending.

The hooks reference explicitly says MCP tools marked
anthropic/requiresUserInteraction cannot have their approval skipped by allow,
even with updatedInput. Those boundaries and existing deny/ask rules remain.
No human identity is impersonated. The lack of a verified response host for the
current interactive session is an integration limitation, not a reason to leave
the read-only detector unfixed or claim that an answer was delivered.

## Verification and independent retest

- New regression cases were assertion RED against the unchanged c621999 detector.
- Full local scanner suite: 160 tests GREEN (144 existing +16 new test methods).
- Existing 10 mutation controls plus nine menu controls: 19/19 assertion RED;
  unmodified suite GREEN. No old tests deleted, skipped or weakened.
- Tests include the caller menu, inline prefix, ANSI CSI/OSC, ordinary/history
  negatives, old screen menu with newer work, selector repaint, episode/restart
  binding, hook upgrades, read-error/backoff, authoritative-signal priority and
  actual-main minimal notification/replay with no raw menu disclosure.
- Independent review of 4a6d354 found three additional cases, now covered: an
  observed blank screen ends its episode while an empty stream delta does not;
  historical headings anywhere in the bounded prefix reject the fallback; a
  question before AskUserQuestion participates in its fingerprint.
- Retest of bf52c32 additionally found delta reclassification bypassing the full
  screen history rejection. Both terminal classification paths now disable menu
  inference on screen deltas; the full snapshot decides menu inference. A Monitor
  regression covers the case with and without an independent inbox question,
  with separate mutation controls for both paths.
- Required static checks run separately before the candidate commit.

Independent retest must pin the new commit against c621999 and re-run the full
suite/controls plus adversarial history, split/repaint observations, hook/source
handoff, same-options new question, crash/checkpoint recovery, privacy and finite
replay budgets. Live installation remains the parent's step after review; the
server continues on c621999. No paid API, native sends/ACK, hook changes or
permission changes were used in these checks.
