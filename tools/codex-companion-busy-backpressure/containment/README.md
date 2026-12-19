# Private reviewed70 source handoff

1. Verify archive SHA256 supplied separately, then extract to a new private directory.
2. Verify `CONTENTS.sha256` (sha256sum -c CONTENTS.sha256).
3. Run `python3 run-socket-free-tests.py` with Node.js and Python3 available. Adapter only relocates hard-coded test-directory references in a temporary copy; reviewed source and original regression.test.mjs remain unchanged. Expected70PASS/0FAIL. Fake subprocesses/filesystem only, no real sockets/provider/backend. On Linux/macOS tests create temporary private test data in OS temp.
4. Validate local-fixes.patch SHA against unchanged local-manifest.json. Compare all four destination preimages to before_sha256 before applying. Base is PR465 e13671a payload over PR464; original four preimages included under baseline. Do not apply to a differing base silently. Verify resulting four source hashes equal after_sha256.
5. Existing sole publisher should use the authorized work branch and usual CI/review. This package does not authorize another writer, merge, production restart or rollout. Root handles routing. Independently review upstream adaptation if context differs.

INSTALL/LIVE: not accepted. Read TECHNICAL-REPORT.md and INDEPENDENT-REVIEW-70.md. Preserve loaded-code identity and old/new-writer exclusion; plan distinct test-owned runtime, rollback and independent acceptance. Do not read personal session stores or run sockets/backend tests as part of this transfer validation.
