<!-- brief: v2 -->

# BRIEF agents-brief-gate-word-tests

Repo: `/var/lib/orca/Dev/hollywool-agents` · SMALL lane (≤ 30 min). Load `ponytail` (lite). Python. Tests only.


См. `orchestration/docs/LANE_BRIEF_GUIDE.md` для пояснений, примеров и порядка приёмки.
Старый раздел «## Каталог артефактов» теперь описан в «Границы» и «Сдача».
Каталог артефактов задачи: `.agent/artifacts/<task-id>/`; id задачи — в НАРЯД.md.

Do not delete, skip, weaken, or narrow tests to make the goal pass.

## Зачем
Coordinator acceptance of #127 (2629271, 24.09): mutation M2 SURVIVED — in `hooks/worker_lane_contract.py` replacing the lookahead
that requires the word `предохранитель` in «## Простое решение» with an empty lookahead leaves `orchestration/tests/test_brief_lint.py`
25/25 green. The owner's rule (fuse / input / self-heal) is only half-tested. The worker panel of #127 disconnected, so this is a follow-up.

## Готовые решения
Reuse the existing parametrised tests in `orchestration/tests/test_brief_lint.py` added by #127
(https://github.com/Vostos007/hollywool-agents/pull/127) — same fixtures, one more parametrised case list.

## Простое решение
предохранитель: the existing brief check. вход: a «## Простое решение» that names only two of three words. самовосстановление: не применимо: tests only.

## Objective
1. Tests: «## Простое решение» naming only two of the three words — each of `предохранитель`, `вход`, `самовосстановление` missing in turn, and the same for `fuse`, `input`, `self-heal` — gives the reason (v2 → BLOCKED). Do not change the regex.
2. Proof: apply M2 (empty lookahead instead of the `предохранитель` one) → a new test RED → restore → green; the same for `вход`. RESULT.md.

## Примеры
- `предохранитель: X. вход: Y.` without the third word → BLOCKED.

## Границы
Your files: `orchestration/tests/test_brief_lint.py` only. Forbidden: any production code, hooks, roster, live Orca panels except the delivery command, `lane gc --apply`, paid calls. Artifacts: `.agent/artifacts/<task-id>/`.

## Гейты
G1 `python3 -m pytest orchestration/tests/test_brief_lint.py -q -p no:cacheprovider` → 25 + yours passed, 0 failed. G2/G3 — the two mutations of Objective 2, each RED then green.
Проверки запускать без `| tail`, без `| head` и без `| grep` после команды теста; полный вывод в файл `.agent/artifacts/<task>/<имя>.log` и код возврата самой команды.
Сломай нарочно, проверка обязана покраснеть, верни обратно.
При красном полном наборе запиши в RESULT команду, sha `origin/main`, имена упавших тестов и строки ошибок; запусти те же тесты той же командой на `origin/main` в своём дереве. Если ошибки совпали, они «вероятно чужие», решение принимает проверяющий. Outcome BLOCKED по этой причине допустим только если ошибки НЕ совпали.

## Вопросы
Как делать (тесты, где код, какой приём) — проверяющему через `lane blocker`. Что делать (требования противоречат, неясно желание владельца) — координатору через `orca orchestration ask`. Координатору напрямую иначе не писать.

## Сдача
RESULT.md в `.agent/artifacts/<task>/` по схеме `orchestration/docs/ACCEPTANCE_SCHEMA.md`; файл гейтов — `.agent/artifacts/<task>/GATES_<task>.md`, корневой `GATES.md` запрещён. Первым действием создай пустой файл `ПРИНЯЛ` в каталоге задачи.
Коммит и `git push -u origin <ветка>` обязательны для сдачи.
`git push -u origin <ветка>`
PR и слияние делает координатор. Последним действием — `lane review --lane agents-brief-gate-word-tests`.
