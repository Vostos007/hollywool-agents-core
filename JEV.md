file	lines	axes	max
.gitignore	16,4	jev_unavailable	-
JEV.md	1,16	jev_unavailable	-
manifest.yaml	78,7	jev_unavailable	-
manifest.yaml	109,8	jev_unavailable	-
orchestration/lane_relay.py	1567,19	jev_unavailable	-
orchestration/lane_relay.py	1741,11	jev_unavailable	-
orchestration/tests/test_lane_relay.py	3145,10	jev_unavailable	-
orchestration/tests/test_lane_relay.py	3164,25	jev_unavailable	-
orchestration/tests/test_lane_relay.py	3365,8	jev_unavailable	-
orchestration/tests/test_lane_relay.py	3374,99	jev_unavailable	-
orchestration/tests/test_lane_send.py	722,43	jev_unavailable	-
jev: 0 ханков чисто, 11 подозрительных, $0.000000, degraded=True

Каталог: `JEV_BACKEND=subscription` запускает роль `catalog_judge` из
`orchestration/jev/roles.yaml` через изолированный `pi` без инструментов и сессии.
На вопрос идут три параллельных голоса: `choice` получает доли голосов,
`noul` получает долю true среди бинарных true/false. Задачи с `score` (фото)
удерживаются без вызова. Неполный или некорректный голос удерживает всю задачу.
Лимиты подписки: 45 с на голос, 90 с на запрос; ключи платного пути не нужны.
По умолчанию остаётся `real`; подписка помечается `jev-catalog-client-sub-v1`,
`catalog-advisory-sub-v1` и `subscription_no_spend`, стоимость — 0.
