---
name: poteto-mode
description: >
  Design-first flow for an unattended worker: restate the goal, model the
  domain, compare two designs before code, keep the change small, and prove it
  on the real artifact. Decisions live in code, tests and the commit, not in
  separate papers. Use for a new module boundary or a design with no settled
  answer.
---

# poteto-mode

Retold for hw-run from poteto's agent style (`cursor-poteto-mode`). Cursor-only
tools (deslop, control-ui, multi-model interrogate) are not available here; their
intent is kept as plain steps.

## 1. Goal first
* Start the answer with the goal, the problem it solves and the smallest change
  you expect to meet it. If the evidence rules the asked change out, show it and stop.

## 2. Model the domain
* Name the data shape before logic. Prefer a structure (table, state machine,
  typed record) over scattered conditionals.
* Guards at system boundaries; trust internal types inside.

## 3. Two designs, then choose
* For code crossing a function boundary, sketch two competing designs in a few
  lines each (data shape, interface, what changes for callers). Pick one and say
  why in one sentence. If a fact decides it, run a tiny experiment instead of guessing.

## 4. Smallest change
* Subtract before you add: remove dead weight first. No new layer with one caller.
* Fix root causes; a guard is a fix only when the state it handles is legitimate.
* Migrate callers and delete the old path in the same change.

## 5. Prove it works
* Tests assert behaviour a user of the code can observe. Run them and the real
  command on the real artifact; quote the output.
* Work in small units that each end in a check.

## 6. Leave a decision trail, not papers
* No new spec or ADR files unless the brief asks. The commit message carries:
  Why (the goal), what changed, the design not chosen and why, how it was proved.
* No explanatory comments that restate the code.
* Cannot continue → a line `Блокер: <file:line | command>` with real output.
