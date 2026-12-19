# Independent receipt acceptance: real-v2 attempt2

Verdict: ACCEPTED for the bounded isolated Codex0.162.0/synthetic-provider canary on exact local v2 payload. No blocking discrepancy or acceptance overclaim was found in the supplied narrow result. Reviewer independently inspected and derived checks from raw receipts; reviewer did NOT execute this runtime attempt.

Pinned payload/harness:
- runtime patch e7de9a1ef726986a491efcbb85dbd6e50ad4561a5297fc8075e63591ff57507e
- broker a3e8df4f6e25f8042c0b2a77f84cff06aa149b09653f5b15b5a400359a53bb53
- lib/codex.mjs d1963d47c81799e7d28f63530bbe8d0bff0773906c299cf6edbe8a1d080225f8
- executed harness e597544805dcb1282398e21d45f9fe195658aa756e02fd65aaddaeba3f04160e
- result85cce4d303cfef4334d4987a7eda36241d3fcdb92b7add5b460610f1fefdf15f
- chronology5e3edcb5f2937fe9394c8ab59dac1eddbebece29d8f2cbc207554ad4efcdf8a9
- owner derivedverification fa74e39be80756dd9fadd51e2453de8df3a6e77374f402464c3341116a732adb
- manifest1d9ff1266bc0c7a4f81c318ef7d7afecfffc2c4ef14abc1fb643cda74f528c9d
All25 manifest-listed files were present and independently matched their SHA256/size. The frozen official native binary was rehashed independently to50ed828f357c655a3c82054d346cab8434f24901f14ec19b8267571bdd008b38, matching recorded0.162.0 identity. No model/broker/MCP tests were rerun during inspection.

Actual process evidence:
- owned broker45918/start1421460
- exactly one wrapper app-server-start: native45926/start1421474, PPID45918; /proc/exe verification recorded official native path.
- exactly one sentinel start45981/start1421528.
- overlapping worker produced exactly one-32001 error; no second backend was started.
- first/subsequent raw worker outputs each status0/completed, same thread, distinct turn IDs, marker HW_CANARY_RESULT_PRESERVED. Both results are retained in two completed turns returned by real paginated history read.
- active includeTurns:false read returned the existing active paginated thread, then first task completed normally.
- idle includeTurns:true request ID4 received the specific includeTurns deprecationNotice between that request and its own response. This confirms actual recovery of the prior P2 notice path, not merely a stale resume notice.

Strict raw monotonic chronology (nanoseconds):
1. before_final_owner_release14216433371302, UTC22:20:06.712572.
2. sentinel signal:15 event14276455354044.
3. sentinel process-exit14276459342949.
4. natural_mcp_exit_observed14276484201381, UTC22:21:06.763276, reported elapsed60.049605676s.
5. post-exit unsubscribe probe14276496354018, UTC22:21:06.775561; response notLoaded, broker responsive.
6. cleanup_start14276502695948, UTC22:21:06.781902.
7. native backend absent observed AFTER ordinary broker shutdown14276591812494, UTC22:21:06.871010.
The sentinel exit occurs before probe and before cleanup; this is natural backend lifecycle cleanup after final-owner release, not a test cleanup-induced exit. Native backend itself remained separate and was closed during ordinary broker cleanup; its observation is not claimed as natural thread-unload timing or exact kernel exit time.

Isolation and cleanup:
- Two captured127.0.0.1 /v1/responses model requests, neither with Authorization. Unique response IDs hw-response-1/2 and message IDs hw-message-1/2 are in raw SSE logs.
- Fresh allowlisted env/HOME/CODEX_HOME, loopback provider, zero configured external model requests, no credentials copied. Optional plugin catalogue disabled in fresh config with source proof artifact; no git commands observed in recorded process chronology. No total-network-isolation claim is justified by the50ms process monitor.
- forced_cleanup[], monitor_errors[], remaining_owned_live[], remaining_owned_zombies[].
- All10 new recorded PID/start-tick identities independently rechecked absent now.
- Old attempt1 PID45412/start1366379 still stateZ/PPID1; separately reported before/after and never signaled by retry. This does not belong to the10 new identities.
- Attempt1 frozen harness/result/chronology hashes remain unchanged; its failure remains in the record, not relabelled as success.
- Runtime source hashes remain unchanged. Published package repo is clean at4472fb3c5a83025110dd5e25feec8b40b858a5ca; frozen Companion repo clean ata9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb.

Remaining limits:
This is one isolated real binary with synthetic model output, one controlled sentinel and two short turns. No HWwork or production load/real external model acceptance. Runtime v2 still only removes busy-to-direct fanout within one broker; global budgets, fresh-cwd/start races, ENOENT/ECONNREFUSED fallback, internal fanout and detached-descendant lease accounting remain outside its guarantee. No new run is needed or authorized by this report. No source edits/publication/merge/installation occurred during review.

Independent derived facts are saved in ATTEMPT2-verification.json alongside this report.

