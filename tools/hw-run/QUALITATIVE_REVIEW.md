# Review fixture evidence

Use an independent reviewer who did not produce the sampled work. The samples
come from reduced observations in a private pilot batch. The review concerns the
evidence and observed decision described in the rubric. Other qualities of the
work remain unknown.

Prepare a diagnostic packet with a new private destination.

```sh
python3 tools/hw-run/hw_qualitative_eval.py prepare /private/evaluation.jsonl /private/new/qualitative
```

Give the qualitative judge only `blind.json` and `judge.template.json`. Give the
human reviewer only `blind.json` and `human.template.json` in a separate session.
Keep the manifest, original labels, source data, and each completed review
private from both reviewers. Verify who actually produced each receipt. The
human receipt must come from a human.

Each reviewer fills their template independently. Set `reviewer` to an opaque
receipt identifier. For each criterion, choose `pass`, `fail`, `unknown`, or
`error` using the rubric in the packet. For a pass or fail, cite relevant
observation field names in `basis`. Leave unsupported criteria unknown. Save
each completed receipt as `judge.json` or `human.json` with mode 0600 next to the
packet. The organizer can run the same readback as the night report.

```sh
python3 tools/hw-run/hw_qualitative_eval.py report /private/new
```

The report exposes response coverage, abstentions, errors, and a confusion
matrix for paired judgments. Calibration needs paired human examples in both
classes. Diagnostic selection favors cases with different observed outcomes.
The matrix does not estimate prevalence or generalize to live work. Reports are
advisory. No routing, policies, or merges are changed.
