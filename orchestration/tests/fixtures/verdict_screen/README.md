# Фикстура сита вердикта (наряд agents-jev-verdict-screen, шаг 3)

11 вердиктов. Источники — настоящие артефакты (главный чекаут — только чтение):

- `evidenced/*.md` — 5 настоящих `VERDICT.md` от 21.09 из
  `/var/lib/orca/Dev/hollywool-agents/.agent/artifacts/<task>/VERDICT.md`,
  дословные копии: `task_13dd0d85ddc5`, `task_5e7bcc42fc5f`,
  `task_9f8f1f607bf3`, `task_dd33af1a318b`, `task_e3b593dfd2c2`.
  Все — ПРИНЯТО с собственной секцией замера проверяющего.
- `stripped/*.md` — те же 5 файлов, из каждого удалена ТОЛЬКО headed-секция
  замера (что именно — в `recorded.json`, поле `stripped_removed` каждой пары;
  остальной текст, включая шапку «Итог:», untouched). Метка: не evidenced.
- `return/pr32_return_pi.md` — настоящий ВОЗВРАТ pi со своими прогонами
  (worktree agents-model-dossier, `.agent/artifacts/jev-measure/`,
  не lane-VERDICT: lane-возвратов 21.09 на диске нет, это зафиксировано
  в LEDGER полосы). Ситом не смотрится (метка return).

`recorded.json` — настоящие нулы (`--keyed`, 3 прогона калибровки, записаны
нулы прогона 3): каждая пара `evidenced > 0.7 > stripped`, возврат 0.02.
Флип любой метки `expect` красит recorded-тест (гейт G4).
