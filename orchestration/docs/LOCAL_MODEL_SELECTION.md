# Local model selection

> **Историческая справка.** Полосы, relay, `lane up` и контроллер слияния сняты 28.10.2026 по решению владельца; описанное ниже про них больше не работает. Процесс - ECC: ветка, PR, check, ревью Codex, `gh pr merge`.

Lane admission no longer calls TypeSafe/Jev, reads an API key, or reexecutes a key wrapper. `JEV_PI=off` remains off; legacy `JEV_BACKEND` cannot silently reactivate network selection. Explicit remote backend requests are refused. `--keyed`, `dispatch_keyed` and `admit_keyed` remain local compatibility entrypoints.

Eligibility is an explicit intersection: roster role, supported permission-preserving launch schema (`lane_start.launch_policy_issues`), installed CLI, current temporary limits, non-deprecated/available record, provider exclusions, paid-use permission and dossier `not_for`. A missing launch contract excludes the route with a reason. Unknown capacity is not free capacity: reservation and launch proof still occur downstream.

Among eligible candidates: fresh declared `Task type:` / dossier `fit` match, then cost class, role priority, stable roster order. No hardcoded preferred model, random choice or remote fallback. Missing/stale fit does not establish capability. This is a transparent deterministic policy, not an AI-quality prediction. A coordinator can request an eligible model explicitly; an ineligible request is refused without substitution.

Reviewers are filtered against worker family, role, cost, limits and task exclusions. Persisted decision identities and current-SHA acceptance remain unchanged. No synthetic probabilities are emitted; `model_call=false` and selection cost is zero, not a claim that model execution is free.

Dependency: install only with the reviewed safe-launch contract change; never install this file alone against an old launcher. Source and mock scenario tests are not runtime availability or quota proof. Tests cover four synthetic capability scenarios, unavailable/paid/limited routes and independent review, not all real models/providers.

The existing explicit Terra admission restriction (repository-stated owner decision dated 21 September: GLM routes must have active exhaustion limits) is retained; this source note is not independent proof of a current user grant. OpenRouter/Kimi exclusions remain unchanged. Generic ranking does not supersede specific model permissions.
