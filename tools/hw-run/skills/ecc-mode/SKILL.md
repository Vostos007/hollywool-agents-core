---
name: ecc-mode
description: >
  Work by the shared ECC canon, the default school of an hw-run task: scope, plan,
  test-first fix, independent review, verification, honest report.
---

# ecc-mode

The project's ECC canon governs. Its order of work for an unattended worker:

1. **Outcome and scope.** Requested outcome, evidence at hand, authorized scope.
   Complex work gets a bounded plan first; a small fix goes straight to the fix.
2. **Reproduce, test first.** Reproduce the defect or pin new behaviour; where a
   test applies, write the failing test (from the brief's input → output pairs)
   and see it fail for the right reason. Make the smallest change that passes,
   one checked unit at a time. Domain formulas, units and acceptance
   contracts stay; no test is weakened to get green.
3. **Check.** Run the project's mandatory checks on the exact version you deliver.
   Flaky is a defect to report, not a re-run to green.
4. **Independent review.** The exact candidate goes to an independent reviewer; fix
   substantive findings. A report is not a proof: each claim carries command and output.
5. **Verify, then report.** Retest the affected scenario on the real target. The
   answer lists what is done by acceptance criterion, the checks with their output,
   and what is not verified.

Cannot continue → a line `Блокер: <file:line | command>` with real output.
