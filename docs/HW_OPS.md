# Операции для координатора

| Остановка | Подкоманда |
|---|---|
| Нужно прочитать базу магазина на HWEU | `hw-ops prod-sql файл.sql` |
| Нужно прочитать журнал службы на HWEU | `hw-ops prod-log имя-службы.service` |
| Нужно снять состояние прода на HWEU (юниты, диск, дамп, TLS, ошибки оплаты) | `hw-ops prod-check --since 2026-10-20T00:00:00Z` |
| Нужно посмотреть открытые замечания в PR | `hw-ops pr-threads PR --repo owner/name` |
| Нужно закрыть выбранные замечания в PR | `hw-ops pr-resolve PR thread-id...` |

Правило разрешения команды: `Bash(hw-ops:*)`.

Новую остановку добавляй отдельной подкомандой сюда, а не разовой командой `!`.

`prod-sql` принимает только читающие запросы и оборачивает их в транзакцию только для чтения.
`prod-log` показывает не более 500 строк. `pr-resolve` сначала проверяет принадлежность каждого
треда указанному PR.
`prod-check` — read-only сбор одним ssh: JSON `{ok, failed_units, disk, db_dump, tls_days_left, log_events}`;
единственная запись на проде — отметка `<sentinel-state-dir>/last-pass`, каталог создаёт владелец
заранее (нет каталога — код 3 и причина в stderr). Сбой ssh — код 1. Сбой любой удалённой
команды-сборщика (systemctl, df, поиск дампа, openssl, find/grep по журналам) — тоже код 1 и причина
в stderr: пустые данные вместо ошибки не выдаются, а отметка `last-pass` в этом случае не пишется.
Невозможная календарная дата в `--since` (`2026-02-30`, месяц 13, смещение `+24:00`) — код 2.

## Repository split

[Private planning inventory](agents-split-inventory.csv) for the 1,224 tracked
files at `prev-rev`. Each row identifies
a source blob and the intended destination of its functionality. Every source
is private. This inventory is not an export list. Always exclude `docs/agents-split-inventory.csv` from export. It is new
relative to the baseline and raises the planned private share to 119/1,225
(9.71%) before further changes. Remove internal links and operational details
from the public README. Preserve required licence notices with approved code.

| Destination after preparation | Files | Handling |
|---|---:|---|
| Private | 118 | 65 infrastructure and deployment files, 24 internal policies or integrations, 24 raw archives, 5 files flagged by the scanner |
| Public candidate | 132 | Review code, tests and licences individually |
| Public candidate | 656 | Extract reusable logic. Inject private settings, endpoints and model choices from the private side |
| Public replacement | 208 | Write synthetic examples. Never copy logs, memory, reviews, work orders or personal data |
| Public replacement | 100 | Establish redistribution rights or independently implement the interface |
| Public replacement | 10 | Generate neutral timer templates. Store real schedules in private configuration |

The proposed private share is 118/1,224 (9.64%) by source path, with 1,106
public destinations (90.36%). The private-only paths represent 1,434,067 of
18,408,713 source bytes (7.79%). These estimates exclude new files created
during extraction. Original mixed files stay sealed until replaced. Before
release count the actual maintained files in both clean trees, including new
private settings, documentation and tests. Count a file maintained on both
sides as private once. Report bytes separately. For each ready package, publish the reviewed cumulative snapshot. Above 10%, continue extracting
generic functionality while reporting the remaining private share. Never split files
artificially, strip safeguards or disclose restricted data to meet the ratio.

1. Keep the existing repository and history private. Use the existing repo-split
   process. Review every changed blob and new path again. Unknown paths default
   to private. Resolve all eight scanner alerts across five files before export.
2. Start with reusable queue and test logic, then generic plugins and example
   adapters. Use synthetic fixtures and public model examples. Keep real secrets
   outside Git, including private Git. Keep privileged scripts, production routes,
   customer data, private model scoring and live runner settings off public runners.
3. Build a fresh allowlisted snapshot locally. Scan files, metadata and dependencies,
   review licensing, run isolated tests with zero unexplained skips and confirm
   a deliberate failure is detected. Require independent review of the exact tree.
4. Only after explicit publication approval create a separate public repository.
   Pin the accepted snapshot in the private project using `public.lock`. Verify
   public checks on disposable runners without private credentials and private
   integration tests on trusted machines. Preserve the 24/7 profile on both sides.
5. On mismatch stop export and restore the last verified pin. Keep the original
   private build usable throughout. Publication cannot be undone by a rollback.

### Finalizing a queued PR

Run `hw-merge --repo "$PWD" --pr NUMBER --finalize` from the exact reviewed
checkout. Use the usual review risk and author options. The optional last
argument `--prepare COMMAND ARG...` runs an operator-supplied command under
the queue lock to update, test, push and obtain fresh review. Use a trusted
local command only. The queue, preparation and CI budget defaults to 90
minutes (`--timeout-min`, 1–240). A stale base or missing proof stops the merge.

The nightly dispatcher offers parallel execution only when GitHub reports
three distinct idle online heavy runners (hw-ci-agents-1 through -3) with the
required labels. Only the first owner dispatch on main can use the hint.
It expires after 90 seconds and must match the checkout SHA. The fast
runner checks all three listeners, slot availability, pressure and at least
26 GiB of headroom on both slices before scheduling both shards together.
Missing, stale or unreadable evidence keeps the two shards sequential.
The slot hook still arbitrates every job at admission. No capacity sample
authorizes skipping a test or relaxing host controls.
