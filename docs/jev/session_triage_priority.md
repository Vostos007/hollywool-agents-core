# session_triage: детерминированные классы P0–P4 (хост-сторона)

Дополнение наряда jev-triage-1013 от 13.10 (спецификация владельца:
`.agent/artifacts/PRIORITY_SPEC_P0-P4.md`). Исполнитель — `orchestration/jev/session_triage_priority.py`
(чистая функция, без сети, ключей и sqlite). Jev остаётся advisory-only: фиксированный
Choice + Score 0–3; reason/owner/next step у Jev не спрашиваются. Итоговый JSON
(task/sessionID, category, priority P0–P4, reason с evidenceID/time, confidence,
action_type, exact next step, blocked_by, owner, age/deadline — только известные)
собирает детерминированный host из проверенных локальных facts; action_type и next
step — предложение, выполнение и права у dot/policy. В Jev не отправляются сырые
терминалы, секреты, суммы, персональные данные (это уже считает `canonical_sample`).

## Классы

- **P0** — подтверждённый текущий вред деньгам/данным/безопасности или невозможность
  оформить/оплатить покупку.
- **P1** — продолжающийся клиентский сбой; близкий доказанный дедлайн; конкретный
  вопрос, ответ на который разблокирует несколько реально зависимых задач.
- **P2** — готовый артефакт (остались review/merge/deploy/live-check); или одна
  заблокированная задача с доступным безопасным следующим шагом; или высокий
  заявленный риск без доказательств (срочная проверка, не эскалация).
- **P3** — обычная незавершённая работа/улучшения.
- **P4** — справочные статусы, дашборды, работающие без вмешательства сессии, тишина/stale.

## Детерминированные правила (`evaluate`, первый совпавший)

| Правило | Условие | Класс | action_type | ping |
|---|---|---|---|---|
| `p0_verified_harm_or_purchase_blocked` | harm/purchase И evidence (id+time) | P0 | escalate | да |
| `unverified_high_risk_check_not_escalate` | harm/purchase без evidence | P2 | check | да |
| `p1_verified_outage_deadline_or_dependents` | evidence И (outage ИЛИ verified imminent deadline ИЛИ dependents≥2) | P1 | escalate, а для dependents — respond | да |
| `ready_artifact_review` | готовый артефакт | P2 | review | да |
| `blocked_single_task_safe_step_check` | одна блокировка + безопасный шаг | P2 | check | да |
| `healthy_running_not_pinged` | здоровая активная работа | P4 | wait | **нет** |
| `silence_or_stale_is_unknown_not_stalled` | тишина/нет heartbeat/stale snapshot | P4 | wait | нет |
| `owner_conflict_check_owner_no_second` | конфликт инструкций владельца | класс по фактам | check (owner) | **нет** |
| `normal_unfinished_work_wait` | остальное | P3 | wait | нет |

До таблицы: `newfact=False` → класс по фактам, но ping принудительно False
(`+no_newfact_no_ping`): старый повторный wait не пингуется, старение никогда
не поднимает класс. Конфликт владельца не запускает второго исполнителя.

## Инварианты

1. **Evidence-шлюз:** P0/P1 только с проверяемым `evidence_id`+`evidence_time`;
   слово «urgent» в чужом тексте доказательством не является. Заявленный вред без
   evidence → P2 + action `check` (срочная проверка, не разрешение опасного действия).
2. **Без усреднения:** проверенный P0/P1 не снижается низким advisory score Jev.
3. **Без подъёма от Jev:** score меняет только порядок внутри класса (rank), не класс.
4. **Тишина ≠ stalled:** отсутствие heartbeat — unknown/P4, не статус сбоя.
5. **Внутри класса** (rank, меньший — первым): ближайший доказанный дедлайн → число
   подтверждённых зависимых задач → время ожидания → наличие безопасного шага → advisory score.
6. Валидация fail-closed: неизвестная категория или score вне 0–3 — ValueError.

## Офлайн-тесты и мутации

`orchestration/tests/test_jev_session_triage_priority.py` — восемь сценариев владельца:
конфликт deadline/severity, старый повторный wait, healthy running, unknown (тишина/stale),
imminent verified deadline, ready fix против cosmetic, uncertain critical → verify, owner conflict.
Контрольные мутации: снятие evidence-шлюза P0, добавление усреднения классом score,
удаление правила healthy_running — каждая обязана краснить соответствующий тест.
