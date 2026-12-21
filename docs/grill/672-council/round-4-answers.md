# Прожарка #672 — ответы оркестратора, раунд 4 (28.11.2026)

Прожарщик: glm-pi / glm-5.4, задание job-example-01 (режим review).

| Q | Ответ |
|---|---|
| Q36 | да: `council revoke` копирует `repo` из записи совета |
| Q37 | да: исключение вида `council` в `collect_job_results` на входе; в `compute_stats` — `keys` и `jobs_without_verdict`; участники без `--task-id` и без `--label`. Ответ Q27 раунда 2 о `collect_job_results` был неверен (поля `work_kind` там нет) — исправлено этим ответом |

Зависимость: #672 начинается от #663 после круга 2 (pr_merge через claim_verdict).

Вопросов владельцу: 0.
