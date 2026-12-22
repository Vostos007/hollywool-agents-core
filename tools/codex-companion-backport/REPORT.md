# Результат подготовки — 29 октября 2026

Подготовлен проверяемый backport против накопления thread subscriptions в Codex
Companion 1.0.6. Это исправление будущего удержания MCP внутри работающего broker;
оно не удаляет уже накопившиеся процессы HWwork и не доказывает устранение всех
причин инцидента. Публикация, merge, установка, изменение HWwork, доступов и
системных лимитов не выполнялись.

## Зафиксированные исходники

- hollywool-agents: исходно чистые `work` и
  `prev-rev`. Исходная ветка сохранена.
  Подготовка ведётся в `fix/hwwork-companion-subscription-backport`, только новый
  каталог `tools/codex-companion-backport/`; PR454/461/460 не переписаны.
- Companion: отдельный новый clone, ветка `fix/hwwork-subscriptions`, base
  `db52e28f4d9ded852ab3942cea316258ae4ef346`.
- Точный upstream PR707: `162f7e8d5ca87a547555e7defd143a9c6ced832a`.
- Финальный локальный Companion commit:
  `a9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb`; дерево чистое.
- Финальный broker SHA256:
  `37295f917880ba8a1dfe35742dd738e2b0c8b1f8b23c75a1928dda5de75254f7`.
- `pr707.patch` SHA256:
  `1000addc8382024b6c0334f7f4df54303dd2f1ea003f3fc6fcbd072569cfe333`.
- `safety-regressions.patch` SHA256:
  `f82ab845cfb9f5966b531d792a110ec65f959507c4b1965a702991e731f564bc`.

Все preimage/upstream/final hashes записаны в `manifest.json`. Проверка installed
broker/protocol совместимости подтверждает точную базу. Дополнительный runtime
файл `scripts/lib/codex.mjs` требует live preimage-readback root перед применением:
SHA256 `7d5324073c0479ec4cab8b1c1fb1fe401addebb7c64130118df7350fca0f6466`.

## Выбор и две необходимые поправки

По первичным исходникам и community evidence выбрано освобождение subscription
после последнего downstream owner. В Codex 0.162.0 delay уже равен 60 секундам;
он действует только при отсутствии subscription и активности. Поэтому изменение
config на то же значение не исправляет удержание. Ссылки на PR707, 580, issues
605/753/526 и конкретные исходники Codex находятся в README.

Чистый PR707 недостаточен для двух обнаруженных сценариев:

1. Resume shared parent после появления child не наследует уже созданного child.
   Закрытие прежнего owner освобождает child. Red-тест подтвердил это. Добавлены
   ограниченные временем владения causal edges, транзакционное наследование
   descendants и восстановление relationships при failed explicit unsubscribe.
2. Пакетные уведомления до ответа `turn/start` теряют thread metadata в capture
   buffer. Existing label test падал также на чистом PR707. Детерминированный
   batched-delivery red-тест подтвердил причину; однострочное исправление применяет
   тот же contract metadata, который уже используется после получения response.

Runtime меняет три файла: broker, protocol declaration и `lib/codex.mjs`.
Тестовые изменения: subscription suite, fake fixture, runtime suite. Нет нового
scheduler, idle kill, signal logic в runtime или изменения security gate.

## Фактически выполненные проверки

Все журналы `*.log.gz` из таблицы лежат в одном архиве `evidence/logs.tar.gz`.

| Проверка | Результат | Receipt |
| --- | --- | --- |
| Original completed/disconnected regression | red: отсутствует unsubscribe | `evidence/red.log.gz` |
| Exact upstream PR707 suite | 22/22 green | `evidence/green.log.gz` |
| Shared-existing-child regression | red на PR707, green с поправкой | `red-existing-child.log.gz`, `green-existing-child.log.gz` |
| Failed explicit unsubscribe restores relationships | red/green | `red-restored-child.log.gz`, `green-restored-child.log.gz` |
| Batched metadata regression | red 1/2, green 2/2 | `red-batched-label.log.gz`, `green-batched-label.log.gz` |
| Final immutable export full suite | **119/119**, 0 skipped | `evidence/release-tests.log.gz` |
| Packaging integration | **4/4** | `evidence/final-packaging-tests.log.gz` |
| Typecheck с generated types Codex 0.162.0 | passed | `release-typecheck.log.gz` и фактический exit 0 |
| Syntax checks broker + codex.mjs / source diff check | passed | фактический exit 0 |

Финальная suite содержит 27 subscription cases: normal/abrupt close,
shared resume/explicit release, fork, detached review, subagents/collaboration,
late children/root results, failed request rollback/nested descendants,
disconnect during gate, reacquire during unsubscribe, timeout/hung request,
bounded retry, retry cancellation и idempotent cleanup.

Промежуточный full run имел 117/118 из-за потери subagent display label; этот
неуспех сохранён в `acceptance-tests.log.gz`, не объявлен зелёным и закрыт
детерминированным тестом и финальным прогоном. Исходные зелёные 113/113 и 118/118
также сохранены отдельно; это другие стадии исходников.

## Реальные процессы Codex 0.162.0 в контейнере

Каждый запуск использовал новый HOME/CODEX_HOME/cwd, один безопасный MCP sentinel,
без скопированных credentials. Единственный model provider — loopback mock.
Версия binary проверялась самим harness. Наблюдение natural exit предшествует
probe и cleanup.

| Сценарий | Наблюдение | Probe | Остаточные собственные descendants |
| --- | --- | --- | --- |
| Control, original broker | 1 MCP остаётся жив через **90.001 s** после close | `unsubscribed` | 0 после cleanup |
| Patched, ephemeral, без turn | 1 MCP естественно выходит через **60.029 s** | `notLoaded` | 0 |
| Patched, synthetic active/shared turn | active без subscribers **70 s**; результат persisted до reacquire; shared owner ещё **70 s**; natural exit после final close **60.088 s** | `notLoaded` | 0 |

Брокеры оставались отзывчивыми. В первых двух случаях model requests=0, в третьем
ровно один synthetic loopback request, внешних model requests=0. Receipts:
`acceptance-control.json`, `acceptance-patched.json`, `acceptance-active-shared.json`.
Это настоящий Codex process/MCP lifecycle, а не внешняя модельная или HWwork
production-приёмка. Final broker digest в каждом patched receipt совпадает с
manifest; последующая metadata-поправка меняет только Companion capture module.

Upstream full suites оставляли detached fixture brokers. После завершения всех
test runners адресно проверены их уникальные source/export paths, test cwd,
pidfiles и PID identities, затем выполнен собственный fixture cleanup. Это
касается только созданных этой задачей облачных fixture-процессов, не HWwork.
Итог записан в `evidence/owned-fixture-cleanup.json`.

## Независимое ревью и оставшиеся ограничения

Read-only reviewer не нашёл финальных runtime blockers. Он независимо проверил
точность обоих diff, 18 hashes и побайтное совпадение 64 export files с final Git
tree. Его собственные tests/live-прогоны не заявляются; результаты выше выполнены
здесь. Найденные им промежуточные ошибки pruning и canary identity/probe/readiness
исправлены до финальной упаковки.

Builder и canary runbook, критерии natural descendant exit/result preservation/
responsiveness и rollback находятся в README. Source-of-truth — manifest и два
патча, плюс локальный Git bundle финальных Companion commits. Ручная cache-правка
не является deliverable.

До live-применения остаются: root сверяет installed preimage нового `codex.mjs`,
независимо принимает итоговый diff, подтверждает headroom/стабильность HWwork и
выбирает поддерживаемый источник плагина для новой изолированной сессии.
Изменение текущих shared brokers, существующих writers, лимитов или scheduler
не входит в выполненную подготовку. Denied/pending tool actions в контейнере нет;
публикация и live-routing не запрашивались этим исполнителем.
