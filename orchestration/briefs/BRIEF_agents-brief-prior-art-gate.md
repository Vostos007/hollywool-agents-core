<!-- brief: v2 -->

# BRIEF agents-brief-prior-art-gate

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 1.5 h). Load `ponytail` (lite). Python.

Do not delete, skip, weaken, or narrow tests to make the goal pass.

## Зачем
Owner, 24.09.2026, two rules, and then: «это не в памяти, а в jev или хуках надо прописать».
1. «не забывай прибегать к поиску через tavily и github, чтобы находить паттерны и решения на открытые вопросы… меньше тратить своего
   времени на написание кода, а прибегать к интеграции того, что сообщество давно нашло и успешно применяет».
2. «не городить суперсложное что-то, а решать за счёт простых системных решений» — the hard rule stays as a fuse; stop the input that
   reaches it; one-step self-heal if it fires anyway.
Today both live only in the coordinator's memory. Same day proof it is not enough: the coordinator raised lane checkout-bonus-visual
BEFORE searching; the community pattern (wrap `BX.Sale.OrderAjaxComponent.editTotalBlock`) was found afterwards and sent as a third
revision. The single brief check at lane start (`orchestration/brief_lint.py::check_brief`, requirements in
`hooks/worker_lane_contract.py::REQUIREMENTS`) must enforce both, so no lane starts without them.

## Objective
_One commit per item._
1. **Prior-art requirement.** Add to `REQUIREMENTS` a check for a section `## Готовые решения` (alias `## Prior art`) that contains EITHER at
   least one `https://` link, OR the line `не найдено` / `none found` followed by at least one quoted search query (proof the search was
   done). Message: «нет раздела «Готовые решения» (Tavily/GitHub)»; fix text names `mcp__tavily__tavily_search` and `gh search code|repos`.
2. **Simplest-fix requirement.** Add a check for a section `## Простое решение` (alias `## Simplest fix`) with the three words
   `предохранитель`, `вход`, `самовосстановление` (or `fuse`, `input`, `self-heal`), OR the line `не применимо:` / `n/a:` with a reason.
   Message: «нет раздела «Простое решение» (предохранитель / вход / самовосстановление)».
3. **Template and guide.** Add both sections with one-line instructions to `orchestration/docs/LANE_BRIEF_TEMPLATE.md` (between «Зачем» and
   «Objective») and a short paragraph with the owner's words to `orchestration/docs/LANE_BRIEF_GUIDE.md`.
4. **Behaviour stays as designed for legacy.** v2 brief missing a section → BLOCKED at `lane up`; legacy brief → WARN only (existing
   `check_brief` split — reuse it, no new mechanism). Text inside `## Примеры` and quotes does not count (existing `_active_text` rule).
5. Tests in `orchestration/tests/test_brief_lint.py` (and `test_hooks_contract.py` if the hook message list is asserted there); RESULT.md.

## Готовые решения
Reuse what exists here: the `REQUIREMENTS` tuple + `check_brief` BLOCK/WARN split is the project's own proven gate — extend it, do not add
a new linter. Pattern reference for «require a section with evidence» in docs linters: none found — queries: "markdown lint required
section with link", "pull request template required section check github action" (GitHub `pull_request_template` + danger-js
`fail()` on missing section is the common shape; we already have the equivalent).

## Простое решение
предохранитель: the lane-start brief check (already exists). вход: the brief text — the only place where the coordinator's intent reaches a
worker. самовосстановление: n/a for a lint; the fix message says exactly which section to add and how to fill it.

## Примеры
- Passes: `## Готовые решения` + `https://github.com/eshoplogistic/bitrix/...`.
- Passes: `## Готовые решения` + `не найдено — запросы: "bitrix sale.order.ajax bonus line", "loyalty checkout min points"`.
- Blocks (v2): `## Готовые решения` with only «посмотрел, ничего нет».
- Passes: `## Простое решение` + `не применимо: чисто документационная правка`.

## Границы
Your files: `hooks/worker_lane_contract.py` (REQUIREMENTS only), `orchestration/brief_lint.py` (only if an alias needs parsing there),
`orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `orchestration/docs/LANE_BRIEF_GUIDE.md`, `orchestration/tests/test_brief_lint.py`,
`orchestration/tests/test_hooks_contract.py`, fixtures under `orchestration/tests/fixtures/` if needed.
Forbidden: any other hook or lane behaviour; roster; paid calls (tests must not call Tavily, GitHub or Jev backends); `lane gc --apply`;
opening, closing or sending to any live Orca panel except the delivery command; `.env` and secrets.
Artifacts: `.agent/artifacts/<task-id>/`.

## Гейты
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests/test_brief_lint.py -q -p no:cacheprovider` | baseline pass count + yours, 0 fail |
| G2 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | same failures as `origin/main` (record both), none new |
| G3 | negative run: remove the new prior-art entry from REQUIREMENTS | its test RED → restore → green |
| G4 | negative run: accept a `## Готовые решения` section with no link and no query | «only words» test RED → restore → green |
Проверки запускать без `| tail`, без `| head` и без `| grep` после команды теста; полный вывод в файл `.agent/artifacts/<task>/<имя>.log` и код возврата самой команды.
Сломай нарочно, проверка обязана покраснеть, верни обратно.
При красном полном наборе запиши в RESULT команду, sha `origin/main`, имена упавших тестов и строки ошибок; запусти те же тесты той же командой на `origin/main` в своём дереве. Если ошибки совпали, они «вероятно чужие», решение принимает проверяющий. Outcome BLOCKED по этой причине допустим только если ошибки НЕ совпали.

## Вопросы
Как делать (тесты, где код, какой приём) — проверяющему через `lane blocker`. Что делать (требования противоречат, неясно желание владельца) — координатору через `orca orchestration ask`. Координатору напрямую иначе не писать.

## Сдача
RESULT.md в `.agent/artifacts/<task>/` по схеме `orchestration/docs/ACCEPTANCE_SCHEMA.md`; файл гейтов — `.agent/artifacts/<task>/GATES_<task>.md`, корневой `GATES.md` запрещён. Первым действием создай пустой файл `ПРИНЯЛ` в каталоге задачи.
Коммит и `git push -u origin <ветка>` обязательны для сдачи.
`git push -u origin <ветка>`
PR и слияние делает координатор. Последним действием — `lane review --lane agents-brief-prior-art-gate`.
