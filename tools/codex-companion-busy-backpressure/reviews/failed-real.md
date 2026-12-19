# Independent read-only inspection: failed real-v2 attempt

Verdict: NOT ACCEPTED as a real-runtime canary. The single recorded attempt failed exit1 due to harness logging, before overlap, metadata, later-turn, idle-history or natural-unload assertions. This failure does not establish a defect in the v2 runtime patch. The prior independent fake-backend7/7 acceptance remains separate evidence.

No runtime process/canary or test was started by this inspection. No source edits, signals, reaping, publication, merge, installation or HWwork action.

Exact artifacts independently hashed:
- run-attempt1.py1e07c5f01a6301eab3cef289c4a812b96532fbbd0f9c20d820b2439e70dced02
- prepared run.py7c43ca360184ed0fbedada32150759a5bfad9ed82b46f7aa92cfcf91d6b3192f
- result.json ec0881aee61db9bd79029047d50d3ee68342b3626cf9a6b8018352c353ee28e3
- chronology.jsonl73a8bf71fcf687867014937b33ad1e5e5f2a522b0cd6f9855d37b4dfbc375200
- manifest.json4d44e462f75800a46df51d134dc7633a0bb37e3e93a7f47b895b4ef68505ed17
All manifest-listed files existed and matched their recorded SHA256/size during inspection.

Failure and correction:
record(event,**fields) was called as record("native_backend_verified",**backend,...), while backend itself contains event:"app-server-start". Python rejects the duplicate event keyword before entering record(). The prepared harness differs in exactly one line, nesting backend=backend. Independent AST parsing and exact text substitution confirmed this correction and no other delta. It fixes the observed collision without overwriting the logger event. The one-shot existing-chronology guard remains. Prepared harness was NOT run. logger_regression.py exercises this call shape without runtime processes; its existing log is evidence of a reported pure regression pass, not a real canary.

Actual chronology:
- Broker45372/start1366347, native45380/start1366355; chronology /proc executable matches official native Codex0.162.0 path. Recorded size294410952/SHA25650ed828f357c655a3c82054d346cab8434f24901f14ec19b8267571bdd008b38.
- Sentinel45450/start1366412 started and listed tools.
- One captured127.0.0.1 /v1/responses request, authorization_present:false.
- canary_failed monotonic13664607524549, UTC22:10:54.886726.
- cleanup_start13664607728793, UTC22:10:54.886935.
- Synthetic response released/completed13664608663908 after cleanup_start. first.stdout contains status0/completed and HW_CANARY_RESULT_PRESERVED. This demonstrates only partial first-worker output during failure cleanup.
- broker/shutdown request/response at13664739691427/13664740228717.
- Sentinel signal:15 at13664742999935 and process-exit13664743438871, both AFTER cleanup_start. No pre-cleanup natural60-second unload proof.
- result passed:false, forced_cleanup:[], remaining_owned:[]; normal broker shutdown was used.

Important limitations found:
1. Plugin discovery was NOT disabled by fresh HOME/CODEX_HOME. Chronology records owned git PID45408/start1366378 running git -c safe.bareRepository=explicit ls-remote https://github.com/openai/plugins.git HEAD. This proves an attempted external plugin-discovery operation, not successful traffic or an external model invocation. Do not claim wholly network-free/plugin-discovery-free execution. Prepared config still lacks a verified plugin-discovery disable. No remedy was guessed/applied here.
2. external_model_requests:0 is a fixed result field, not a network-observation counter. The sole configured model provider was loopback, one loopback model request was captured without Authorization, and no inherited credentials were copied. These facts support the model-isolation intent; they do not measure all outbound activity, especially given the git operation.
3. helper.live excludes Z state. Independent current /proc read found the same owned PID45412/start1366379 still present as zombie, PPID1; seven other recorded identities were absent. Thus remaining_owned:[] correctly means zero LIVE owned identities, not zero /proc entries. No signal/reaping was attempted; zombie identity is recorded separately from live resource acceptance.
4. backend_exits_observed stores original start events plus live_after_cleanup:false. It is a post-cleanup liveness snapshot, not an exit-event/timestamp journal. Avoid presenting it as a measured natural backend exit.
5. All central acceptance assertions after the logging line are unexecuted: BUSY overlap/no-extra-backend, concurrent metadata read, later turn/result persistence, idle full-history/notice and natural MCP release/probe. Prepared correction alone cannot close those gaps.

Frozen state rechecked:
- v2 runtime patch e7de9a1ef726986a491efcbb85dbd6e50ad4561a5297fc8075e63591ff57507e
- broker a3e8df4f6e25f8042c0b2a77f84cff06aa149b09653f5b15b5a400359a53bb53
- codex.mjs d1963d47c81799e7d28f63530bbe8d0bff0773906c299cf6edbe8a1d080225f8
- published package repo clean at4472fb3c5a83025110dd5e25feec8b40b858a5ca
- frozen Companion repo clean ata9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb

Remaining blocker is incomplete real-v2 acceptance after an exhausted single-attempt authorization. No rerun was attempted. Further runtime evidence requires explicit renewed authorization after resolving the harness/isolation questions.

