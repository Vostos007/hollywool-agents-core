# Jev FIT — где модель приносит пользу

> **Историческая справка.** Полосы, relay, `lane up` и контроллер слияния сняты 28.10.2026 по решению владельца; описанное ниже про них больше не работает. Процесс - ECC: ветка, PR, check, ревью Codex, `gh pr merge`.

Наряд `task_example` (полоса `jev-fit`). Преемственность: `jev-audit` (#180, commit `prev-rev`).

## 1. Для чего создан Jev (TypeSafe SystemOne)

Официальная документация:

- Обзор SystemOne: https://docs.typesafe.ai/
- API reference (state + questions): https://docs.typesafe.ai/api-reference
- Модель `jev-1.13.0`: вероятностные ответы без генерации текста; примитивы **Noul** (0..1), **Choice** (до 255 вариантов), **Score** (шкала).
- Прямой endpoint (у нас по умолчанию): `https://api.typesafe.ai/v1/systemone`
- Цена (проверено в `docs/JEV_SYSTEM_ONE.md`): ~$0,042 / 1M входных токенов; выход бесплатен.

Ограничения, важные для hollywool-agents:

- State до ~32k токенов; вопросы задаёт код (`orchestration/jev/rules.py`), не модель.
- Jev **не** заменяет тесты, мутации и человека на деньгах/проде — только сужает внимание или подсказывает маршрут.

### Кейсы «судья / классификатор» (внешние, ≥5)

| # | Ссылка | Релевантность нашим задачам |
|---|--------|-----------------------------|
| 1 | https://arxiv.org/abs/2306.05685 (LLM-as-judge) | Сравнивать решение Jev с **итогом** (тесты, ПРИНЯТО), не с мнением модели — метрика для dispatch/skill_route. |
| 2 | https://learn.microsoft.com/en-us/azure/architecture/patterns/circuit-breaker | Единый фолбэк при недоступности API; реализовано через `registry.log_fallback` + правило `on_unavailable` в `roles.yaml`. |
| 3 | https://github.com/devagrawal09/jev-review | Исходный паттерн «сито» по диффу (Score по осям) — наш `diff_screen.py`. |
| 4 | https://github.com/openai/evals | Рубрики и пороги для автоматической оценки — аналог `self_check` / `verdict_screen`. |
| 5 | https://github.com/langchain-ai/langchain/tree/master/libs/langchain/langchain/evaluation | Choice/Score для маршрутизации и гейтов — аналог `skill_route` и `guard`. |
| 6 | https://github.com/crewAIInc/crewAI/blob/main/docs/en/concepts/evaluation.md | Разделение ролей «воркер vs проверяющий» — `dispatch_worker` / `dispatch_reviewer`. |

## 2. Карта ролей (16 мест)

Реестр: `orchestration/jev/roles.yaml`. Вызов HTTP только через `registry.ask(role, …)`.

| # | role id | Модуль | Тип | Польза | Задержка | При сбое | Вердикт |
|---|---------|--------|-----|--------|----------|----------|---------|
| 1 | dispatch_worker | dispatch.py | choice | измерено: 57/863 degraded в audit | ~0,3 с/вызов | первый cheap воркер | **оставить** |
| 2 | dispatch_reviewer | dispatch.py | choice | по документации + audit | ~0,3 с | priority.reviewer | **оставить** |
| 3 | diff_screen | diff_screen.py | score | сито relay; польза косвенная | N×ханк | fail-open сито | **оставить** |
| 4 | verdict_screen | verdict_screen.py | noul | гейт «свой замер» | 1×/сдача | full review | **оставить** |
| 5 | review_depth | review_plan.py | choice | focused/full план | 1× | full review | **оставить** |
| 6 | guard | guard.py | noul | блок опасных команд pi | 1×/команда | не блокировать | **оставить** |
| 7 | skill_route | skill_route.py | choice | подсказка скиллов | 1×/промпт | полный список | **оставить** |
| 8 | self_check | self_check.py | score | самопроверка objective | K×критерий | пропуск check | **оставить** |
| 9 | night | night.py | noul | безопасность ночного бэклога | N×строка | unsafe | **оставить** |
| 10 | doc_stale | doc_stale.py | noul | устаревшие доки | N×секция | нет вердиктов | **оставить** (редкий cron) |
| 11 | catalog | catalog.py | choice | распознавание задач API | batch | hold | **оставить** |
| 12 | text_standard_eval | text_standard_eval.py | noul | качество карточек RU | 4×карточка | skip row | **оставить** (offline eval) |
| 13 | shopware_photo | shopware (вне репо) | score | фото/медиа | — | правила | **описать** (CI Shopware) |
| 14 | relay_diff_cli | cli.py → diff_screen | score | subprocess relay | как сито | как сито | **оставить** |
| 15 | pi_guard | pi_jev.ts → guard | noul | хук pi | subprocess | как guard | **оставить** |
| 16 | pi_skill_route | pi_jev.ts → skill_route | choice | хук pi | subprocess | как skill_route | **оставить** |

Живые замеры трёх **точек входа** (без ключей в логе; `HW_SECRETS_ALLOW_PROD=1`):

```bash
PYTHONPATH=. HW_SECRETS_ALLOW_PROD=1 python3 -m orchestration.jev.live_roles_probe --out PATH
```

1. `orchestration/jev/skill_route_hook.py` — JSON `{"prompt","cwd"}` на stdin (как Claude Code).
2. `night_worker_entry.NIGHT_JEV_ARGV` — тот же argv, что срез ExecStart ночного воркера (stdin → night).
3. `dispatch --admit` — путь `lane up` до Jev (`admit_keyed`).

`model`/`endpoint` — только `actual_model` и TypeSafe URL из **свежей** строки `JEV_COST_LOG` с `probe_id` (старый журнал не засчитывается).

Поля реестра `api_key_env` и `question_type` используются в `registry.ask`: ключ по имени (`JEV_API_KEY_ENV` → `client._post`), тип вопроса сверяется с `questions`.

## 3. Единый источник правды

- `orchestration/jev/roles.yaml` — endpoint, `api_key_env`, `question_type`, `on_unavailable`, `owner`.
- Сторож: `test_jev_registry.py::test_no_direct_backend_ask_in_jev_modules` и удаление роли → `RoleNotRegistered`.

## 4. Фолбэк

- Журнал: `jev_fallback.jsonl` (рядом с `jev_cost.jsonl`, env `JEV_FALLBACK_LOG`).
- Строка: `{"event":"jev_fallback","role","reason","task","ts"}`.
- Тесты: `test_jev_registry.py` (на каждую in-repo роль).

## 5. Замер расхода

- `JEV_COST_LOG` + `JEV_KIND` (= role id) + `latency_ms` / `actual_model` в `client._cost_log`.
- Сводка задержки: `python3 -m orchestration.jev.registry --cost-log PATH --json` (p50/p95 ms, не стоимость).
- **Суточная сводка всех ролей** — раздел 6 ниже (живой замер за 26.09–27.09.2026).

## 6. Живой замер и сутки (27.09.2026)

Источник: `~/Dev/hollywool-agents-main-tools/orchestration/state/jev_cost.jsonl` (10 165 строк) и `jev_fallback.jsonl` (36 строк), окно 26.09 12:00 → 27.09 12:00 CEST. Журнал в `~/Dev/hollywool-agents` не пишется с 23.09 — рабочий журнал живёт в main-tools.

### Три точки входа

| точка | итог | модель | задержка |
|---|---|---|---|
| skill_route_hook (хук Claude) | rc=0, без сбоя | jev-1.13.0 | 313 мс |
| night (запуск ночного воркера) | rc=0, без сбоя | jev-1.13.0 | 251 мс |
| dispatch --admit (ручной запуск без обёртки ключа) | rc=0, сбой: ключ `PI_TYPESAFE_API_KEY` не задан — артефакт ручного запуска, не боевой путь | — | — |

Зонд третьей точки (`live_roles_probe`) ищет наряд по жёсткому пути и с первого раза не сработал (rc=1); проверку сняли вручную нарядом из `accepted/`.

### Сутки по ролям

| роль | вызовов | входных токенов | p50 мс | p95 мс |
|---|---|---|---|---|
| diff_screen | 864 | 1 241 657 | 289 | 379 |
| verdict_screen | 27 | 70 132 | 296 | 398 |
| без роли (старый код relay до слияния #185, 12:23–17:06) | 67 | 81 166 | — | — |
| dispatch_worker / dispatch_reviewer / review_depth / guard / skill_route / прочие | 0 в журнале | — | — | — |

Итого 958 вызовов, 1 392 955 входных токенов, около **$0,06 за сутки** (по цене $0,042 / 1M входных токенов). Поле `cost` во всех строках этого окна пустое (`null`) — расход считаем только по токенам.

Фолбэк `review_depth` сработал 36 раз с причиной «ключ `PI_TYPESAFE_API_KEY` не задан»: каждый раз проверка уходила по правилу `fail_closed_full_review`.

### Находки

1. `review_depth` не получает ключ: `lane_relay.py:767` и `lane.py:1067` зовут `review_plan.plan` в своём процессе, минуя `keyed.reexec_with_key` — обёртка ключа есть только в CLI `review_plan.py:299` (флаг `--keyed`). Отсюда 36 боевых фолбэков за сутки и всегда «полная» глубина проверки. Выбор воркера (`dispatch`) сломанным не доказан: боевые подъёмы шли с явным `--worker` и `degraded: False`; в фолбэк ушёл только ручной запуск `--admit` без обёртки ключа — это ожидаемо.
2. Поле `cost` в этом окне не пишется (везде `null`) — сводку денег можно строить только по токенам, не по фактической цене.
3. Хуки `guard`, `skill_route` и хук pi пишут не в этот журнал — их суточный расход не измерен.
4. Зонд третьей точки входа привязан к жёсткому пути наряда и падает, если наряд лежит не там.

## Варианты для владельца (не выключать без решения)

1. **doc_stale** / **text_standard_eval** — редкие; можно вынести в weekly cron только при росте счёта.
2. **shopware_photo** — оставить rule-based fallback в Shopware; Jev только при явном ключе.
3. **dispatch** — при стабильном roster >90% одного воркера рассмотреть отказ от choice (только правила), с потерей адаптации к наряду.

