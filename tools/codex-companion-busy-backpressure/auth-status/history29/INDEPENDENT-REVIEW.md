# Independent review: local P2 authentication probe correction

ACCEPTED for exact local patch87a211ed49d5cfccbf9461663b85cf0b719a94c34d502232276aaf06ba0db303 over published928d4cbcd5711a04396becfe258107848cc5d7ea runtime. No blocking findings identified. Test artifact3915dac98d6444308c580d43521eaf150dffed66b896af0027ed0f6916a07837. No publication/merge/deployment acceptance is implied.

Scope:
- Only plugins/codex/scripts/lib/codex.mjs and scripts/codex-companion.mjs differ between supplied baseline and patched snapshots.
- Both pre/post SHA256 and Git blobs independently matched manifest:
  codex-companion before5afe33b09f7441aaf69a4d6cc31381d5e856582d1b2e6b5f3f7178055d787ed9/83df468ad3eec7687e9ab5eee935751ecf70d6d0, afterf820bc929dec6044304de8be77b999eb7d5b203ec399d52099f3b41e083e4d0e/226cb179f93c637806c1e241eb14b3d9a8f463d9.
  lib/codex beforec48cd01da18645764f2f9f9c5d69db3fe792c25fe94e300e54aac06d30053508/f5ea44cb23dea0b3bebf7ef0eaf70191076ddcbd, after0c15ab1d5f0331210fc70f57e4a5eea261ca7573b9037dee239e567070e96d3f/0dec4ed7656dd0376fc9d8b77f52f6cab7ab7081.
- Reviewed actual affected functions, client/lifecycle connection paths and setup/render consumers. No network/external source lookup required or performed.

Behavior:
1. Fresh auth status no longer forces reuseExistingBroker:true, which rejected missing identity before any valid status probe. It now uses the existing serialized ensure path, which may create one shared broker. Known verified state is reused. Explicit options/env endpoints still require recorded identity; legacy/mismatch/corrupt/unavailable state stays held and does not trigger automatic replacement.
2. Outer connection failures and inner account/config RPC failures return loggedIn:null with explicit unverified detail; defaults verified:null/requiresOpenaiAuth:null remain intact. CLI unavailability likewise returns loggedIn:null, not an account logout claim.
3. Known ChatGPT/API-key/no-auth-provider results are unchanged. API-key configured status remains unverified in the existing implementation; this patch does not claim key validation. A positively reported account:null/requiresOpenaiAuth:true remains loggedIn:false.
4. Setup ready is always Boolean. Unknown auth yields ready:false but does not prescribe login because requiresOpenaiAuth is null. Known logout still offers login. Setup renderer displays auth.detail, so it preserves the unknown explanation. Stop-review hook uses availability, not this auth probe; no security gate change was introduced.
5. Probe does not use withAppServer/direct-retry callback. RPC/transport/startup uncertainty is not replayed. Source path reaches no thread/start/resume/fork/turn method for status. Authentication account/read uses refreshToken:false; this does not establish network-free behavior on a real Codex backend.

Independent socket-free red/green:
- node --test auth-probe.test.mjs: exit0;29 passed,0 failed,0 skipped;795.052018ms.
- AUTH_PROBE_SOURCE=/workspace/companion-auth-probe-fix/baseline node --test auth-probe.test.mjs: expected exit1;3 passed,26 failed,0 skipped;291.539503ms.
- Syntax checks for both patched modules and test passed.
Harness executes actual extracted lifecycle/client/base/facade/auth/report bodies with fake availability, transports and spawn; real private temporary filesystem only. No subprocess/backend/socket/model/network operation is started by these tests. Covered fresh ChatGPT/API-key/no-auth/known-logout fixtures, verified reuse, legacy/mismatched/unavailable/corrupt metadata, explicit options/env and ambient endpoint routes, unknown endpoint, account/config/initialize errors, ENOENT/ECONNREFUSED during reads, provisional spawn failure,8parallel probes with one startup/busy unknown/no fallback, missing CLI and setup consumers. Method assertions allow only initialize/initialized/account-read/config-read. Source snapshot fake boundary does not prove real native startup/auth integration.

Limits:
- Silent/nonresponding account/read or config/read still has the preexisting unbounded request wait; this patch neither adds a deadline nor claims to fix it.
- Real native auth/account/provider behavior, catalogue/MCP/process costs and deployment are untested here. A fresh probe deliberately may create one broker; this is not a global resource budget.
- Malformed/unexpected successful protocol responses remain governed by existing parsing; broader response-schema validation is outside this minimal correction.
- Existing repository CI attempt2 SUCCESS on old928d is not CI evidence for this new local auth patch. New packaging/commit validation remains the owner's responsibility.
- Original PR branch remained clean at928d during review. No source edits, agents, publication, sockets/backend/full70suite or HWwork activity by reviewer.

Raw independent red/green logs are alongside this report. Acceptance is tied to these exact patch/test hashes and must be re-attested if packaged/committed bytes change.

