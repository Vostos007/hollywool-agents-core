# Orca inbox fixtures

`question.json` has the envelope and JSON-string payload shape captured from `orca orchestration inbox --full --limit 200 --json` on 2026-09-23. Runtime IDs and human question text are sanitized; keys and types are preserved.

`reply.json` снят с живого вывода `orca orchestration inbox --full --limit 200
--json` 2026-09-23 (пилот exchange-pilot): настоящий ответ координатора на
`orca orchestration ask`. Runtime IDs sanitized; keys, types and the JSON
payload line preserved as captured (payload is `null`; the answer text is in
`body`).
