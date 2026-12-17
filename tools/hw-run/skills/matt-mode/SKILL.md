---
name: matt-mode
description: >
  Spec-first flow for an unattended worker: write down the decision (spec or
  ADR) before code, build test-first in thin vertical slices, review the diff
  against the spec, and extend the docs after every review round. Use when the
  task needs a spec or ADR, spans several zones or sessions, or the
  requirements still have open questions.
---

# matt-mode

Retold for hw-run from the Matt Pocock skills flow (github.com/mattpocock/skills,
`ask-matt`: grill-with-docs → to-spec → to-tickets → implement with tdd and
code-review). You work without a human: the interview already happened in the
brief. Do not ask questions; record open questions instead.

## 1. Pin the decision in the repo first
* Find the project glossary (`CONTEXT.md` or `GLOSSARY.md`) and `docs/adr/`.
  Use their words for the domain. A new or overloaded term goes into the glossary.
* A hard-to-reverse choice (data shape, interface, dependency) → a short ADR in
  `docs/adr/` (context, decision, consequences). Otherwise a spec in
  `.scratch/<topic>/spec.md`: goal, behaviour, acceptance checks, out of scope,
  open questions.
* The brief's decisions are already made. Write them down; do not reopen them.

## 2. Split into tracer-bullet slices
* Each slice is a thin end-to-end behaviour with its own check.
* List the slices in the spec with their blocking order. Build blockers first.

## 3. Build each slice test-first
* One failing test for the behaviour a caller can observe, then the smallest code
  that makes it pass, then tidy. Repeat per slice.
* Keep deep modules: a lot of behaviour behind a small interface at a clean seam.

## 4. Review against two axes before commit
* Standards: does the diff follow the project's own rules?
* Spec: does every acceptance check in the spec hold, with evidence?
* After the review, update the spec or ADR with what changed or was learned.
  The docs must describe the code as committed.

## 5. Finish
* Commit code, tests and docs together. The answer lists: slices done, checks run
  with output, docs touched, open questions left.
* Cannot continue → a line `Блокер: <file:line | command>` with real output.
