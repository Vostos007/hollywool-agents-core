# hw-run: review, права и установка

[Основной документ](HW_RUN_NATIVE.md).

## Review runs inside pasta + bwrap (owner 28.10)

`--task-mode review` (the default) starts the program, with its normal argv, behind `pasta` and
`bwrap` (`/usr/bin/pasta` from the `passt` package, `/usr/bin/bwrap`; no root needed).
`request.json`, `result.json` and the `hw_accept` receipt carry `confinement: bwrap_read_only`;
implementation carries `full_access_bypass_flags` and is not wrapped. Any other value in a receipt is
refused (`reviewer_not_confined`). `command.json` keeps the wrapper in `sandbox` (run as `sandbox + argv`).

`bwrap_prefix` in `hw_run.py` (one function):

- Network: `pasta --config-net --no-map-gw -t none -u none -T none -U none -- bwrap ...`. A private
  network with internet and DNS. The separate network namespace keeps the host's loopback
  services and abstract unix sockets out of reach; `--no-map-gw` stops the gateway address from
  mapping to the host; the routes below close the listed private ranges and the host addresses
  found at start (an address outside those is not covered); nothing is forwarded in. `nft` is not installed on the
  server, so the private ranges are closed with `ip route blackhole` after every copied host route that overlaps them is removed (a more specific route would win over the blackhole; if the host itself sits in a private range, review has no network and fails closed) (10/8, 172.16/12, 192.168/16,
  169.254/16, 100.64/10, fc00::/7, fe80::/10 and the host's own addresses; found live: without it
  the local docker bridge address/port was open). bwrap runs with `--unshare-user --cap-drop ALL`,
  so the program has no capabilities and cannot remove the routes (tested: `ip route del/flush`
  give "Operation not permitted"). A failing `ip -o addr` (missing, error, timeout, non-zero rc)
  refuses the review before it starts: an empty address list would silently leave the host's
  public addresses reachable (fail closed; only a successful listing may come back empty).
- Filesystem: system folders (`/usr /etc /opt /bin /sbin /lib /lib64`) read-only; `/dev`, `/proc`
  (own pid namespace: host processes cannot be seen or signalled), `/tmp`, `/run`, `/var` and an
  EMPTY `$HOME` are fresh tmpfs, so the rest of the host (other projects' `.env`, `~/.config/*`,
  `~/.ssh`, Infisical, `/run/user`, docker.sock) does not exist for the reviewer. Into the empty
  home only these are bound read-only: `~/.local/bin`, `~/.local/opt`, `~/.local/lib`,
  `~/.local/share/cursor-agent`, `~/.local/share/uv` (the programs and toolchains; the uv
  folder is the target of the `~/.local/bin` tool links, so without it a linked MCP server
  would be dangling) and the work folder (the repo top
  folder; for a worktree also the git common dir, found with `git rev-parse`). Every `.env*` in
  that folder is emptied, at any depth, a symlink through its target; so is every unix socket in it
  (a read-only mount still allows `connect()`). The scan runs once at start: a `.env*` created
  on the host during the run would be visible (residual). System secrets are masked the same
  way over the mounted `/etc`: `environment`, `*.env` and `*secret*` file names are emptied.
- Work folder safety: a repo top or git common dir that is HOME, holds HOME or holds the job store
  refuses the review before launch (the read-only bind would undo the empty home). `.git` is scanned
  too (`.env*`, sockets; `objects` skipped), and every git config (`config`, `config.worktree`, linked worktrees, `modules/**`) is rebuilt from
  `git config --list --null` with a key whitelist (core, extensions, branch, remote and submodule url/fetch
  with the login stripped; no includes, credentials, headers, aliases or commands; files an include pointed
  to inside the bound folders are emptied; a symlinked or unparseable config refuses the review); `git log` and `git diff` keep working.
- Writable: `<job>/scratch` (a host folder bound in; it stays after the job as a record until
  `hw-run prune` or the daily automatic cleanup started by `hw-run task` removes it), `/tmp` and `$HOME` (tmpfs, they vanish); `/var` and `/run` are remounted read-only. The program's own folders (pi `~/.pi`; cursor `~/.cursor`, `~/.config/cursor`;
  agy `~/.gemini`; Codex `~/.codex`; Claude `~/.claude`; opencode2 `~/.config/opencode`, `~/.local/share/opencode`, `~/.cache/opencode`) are `--overlay` mounts: writes go to `<job>/overlay`, deleted after the job (also after an
  error or cancel); the originals are not changed. Its auth files stay readable, otherwise the
  model would not answer.
- Environment: `--clearenv` plus a whitelist (`PATH LANG LC_ALL LC_CTYPE TERM USER LOGNAME SHELL`,
  `HOME`, `TMPDIR=/tmp`, `PWD`, the program's adapter variables). The wrapper itself is started
  with an empty environment, so `/proc/1/environ` holds nothing.
- MCP: an allowlist, not a blocklist. Only the local stdio servers `codegraph`, `serena` (`uvx`) and
  `graphify` (`graphify-mcp`) stay, matched by name and command: the command and its link target must
  resolve, on the PATH the review itself gets, inside the mounted system folders or the exported
  `~/.local` toolchain (a work-folder or `/tmp` binary is dropped), and no argument carries a URL,
  `git+`, `file:` or a uvx dependency-source option (`--with*`, `--index*`, `--extra-index-url`,
  `--find-links`, `-f`); `--from` stays only for serena, pinned to the exact upstream commit
  (40-hex SHA, `SERENA_FROM_RE`). No `url` or network `type`. Every other key with "mcp" in its
  name is dropped. A file mentions MCP when its parsed JSON has any key with "mcp" at any depth
  (`\u`-escaped keys included); a file that does not parse but carries `mcp` or `\u` bytes, and
  so cannot be checked, refuses the review. This is applied to the program's own settings
  (written into the overlay layer; scanned up to depth 3, JSON up to 2 MB; a symlink to a folder
  is followed into its target without the skip list, so a linked `cache` cannot hide a config)
  and to the project files `.mcp.json`, `.cursor/mcp.json`, `.pi/mcp.json`, `.gemini/settings.json`,
  `opencode.json(c)`, `.opencode/opencode.json(c)` in the repo top and in every folder down to the work
  folder (a scrubbed copy is bound over them). `opencode.jsonc` may carry `//`, `/* */` comments and
  trailing commas, as opencode reads it; opencode's own `mcp` section (`mcp.<name>`, not `mcpServers`)
  is a key with "mcp" in its name and is dropped whole.
- Plugins: agy's `~/.gemini/config/plugins` (ponytail, a link outside the sandbox) and opencode2's
  `~/.config/opencode/plugin`, `~/.config/opencode/plugins` are an empty tmpfs in
  a review and are not scanned for MCP (`REVIEW_HIDDEN`). Plugins help write code; a code task keeps
  them, because it runs without this sandbox. A plugins folder that is itself a symlink refuses the review.
- No `pasta` or `bwrap`, or a probe start that fails, refuses the review before any job exists;
  there is no unsandboxed run.
- Proofs that read the program's state (Cursor model list, AGY conversation, Codex rollout, opencode2
  session export) run in the same sandbox or read its overlay layer.

Named residual risks: (1) the reviewer holds its own program's token and has a shell and the
internet, so it can use that token and reach public internet services (the routes above close only the
listed private ranges and the host addresses found at start; native modes were not restored:
the limit is the environment); (2) a `.env*` created on the host during the run stays visible (the
scan is made once at start); (3) cursor's remote plugins (Google and the like) sit outside its MCP
config. Read-only means the filesystem and the host network. Risks (1) and (3) are accepted by the
owner (19.11.2026): the reviewer keeps its token, shell, internet and cursor's remote plugins
(audit item SEC-06 (в)(г)).

## Skills in a review brief

A review starts with an empty `$HOME` (a tmpfs), with the shared read-only tool folders and the
selected program's overlays. A skill file outside the work folder might not be visible to the
reviewer. Put its text in the brief, or refer to a copy in the work folder. Implementation sees
the real `$HOME`.

**opencode2 in review (owner 30.11; the 28.10 ban is lifted)**: `opencode2 run` would join the shared
background service (`opencode serve --service`), which works outside the sandbox (live 28.10: its
`shell` tool wrote to the repo and read `.env`). A review therefore starts it with `--standalone`: a
private server in the `run` process itself, inside bwrap, gone with the run (own PID namespace,
`--die-with-parent`). Implementation keeps the shared service and its argv (`--standalone` only in
review, `REVIEW_ONLY` in the tests). The network namespace keeps the host's loopback service out of
reach either way. Its state folder (`~/.local/state/opencode`: the background service endpoint, prompt
history) is not bound. In its overlay layers: `opencode.json(c)` is scrubbed (comments allowed); the
history of every other session (`snapshot`, `storage`, `tool-output`, `shell`, `log`) and the plugins
are empty folders; `opencode.db`, its `-wal`/`-shm` and `mcp-auth.json` start empty (`REVIEW_FRESH`):
the review creates its own session store instead of copying up the user's 1.9 GB one. `service.json`
(the service password in `~/.config/opencode`) starts empty too (`{}`): `--standalone` needs no
background service, so a review has no password to read and print (checked in the real sandbox
30.11 without a model call: `--version`, `session export --standalone`, `run --standalone` with a
nonexistent provider all answer without it). `auth.json` stays readable like any auth file. The model proof (`session
export`) runs in the same sandbox with `--standalone`; an abnormal end does not ask the shared service
for an interrupt: nothing of the review ever reached it. In implementation hw-run still requests a
session interrupt through the service API; an unsuccessful interrupt is noted in the result, not treated
as containment. Checked in the real sandbox 30.11 without a model call (`--version`, `session export
--standalone`, HTTPS egress); a model call from inside the sandbox is not verified live.

**Credential values in the receipt (owner decision Б, 30.11)**: credential-file values are NOT masked
in the receipt. The value-matching redaction that briefly existed after the review return of 30.11
(`CREDENTIAL_FILES`, `mask_credentials`) was removed on the owner's decision: the review model reads
its own auth file inside the sandbox (it would not answer otherwise), the same way pi and cursor-agent
run outside hw-run, and the receipt keeps the program's answer as-is (`answer` is the program's own
text and is not rewritten). What still runs is the pattern-based `redact` (Bearer, `sk-…`, secret
assignments) on the stderr tails and error signatures that go into the receipt and the journal. The
raw `stdout.txt` and `stderr.txt` in the job folder are the run's evidence and are not masked: they
stay private to the job folder (0600, removed with the job). General credential protection (the
file itself, its copies, the session store) is a separate task, not this one.

cursor-agent: the probe numbers above were taken while a Claude hook
(`coordinator_card_after_compact`) still denied its Shell and Write tools, so the sandbox was
shown with its Read tool. That hook was retired on 28.10.2026 (`RETIRED_HOOK_NAMES` in
`install/register_hook.py`); no live config denies cursor tools now. Repeat the cursor probes
before relying on those numbers (audit 19.11.2026, docs/HOOKS_INVENTORY.md §5.8).

## Residual risk of implementation (read this)

In `implementation` there is no sandbox and no read-only mode. Every agent runs as the host user
(`orca`) and asks nothing:

- It can write, change and delete any file that user can reach, inside or outside the workdir,
  and run any command (`bash`, shell, package and git commands, `git push` included).
- hw-run adds no MCP filter in implementation: the agent gets the MCP servers its runtime and
  that runtime's settings give it. Whether a call needs approval also depends on the runtime
  (hw-run starts cursor with `--approve-mcps`, pi with its builtin MCP extension on). That can
  include writes to outside services.
- cursor-agent sees the Google plugins of the owner account (gmail, calendar and the like),
  including tools that send mail and delete messages or events. Nothing in hw-run stops a call.
- The gbrain MCP has destructive tools (page and fact deletion, overwrite). They stay available:
  see the owner decision below.
- hw-run keeps no list of files an agent touched: use `git status` / `git diff` of the workdir.
- Environment (owner 19.11.2026): the agent gets a whitelist, not the coordinator's whole
  environment — `WORKER_ENV_ALLOW` in `hw_run.py` (the review list plus home, temp, XDG folders,
  the user's systemd bus, pip/uv caches, proxies and CA files) and the program's adapter variables.
  Session tokens, Orca and Claude variables, `GIT_ASKPASS`/`GIT_CONFIG_*`, `SSH_ASKPASS` and other
  names outside the list are not passed. The same list is used for hw-run's git reads of the work
  folder after the job and for the night cycle's test runs and git calls; only `gh` and the network
  git calls of the night cycle (exactly `git -C <folder> push|ls-remote|fetch|pull|clone`) keep the
  full environment, because they log in to GitHub; any other git form gets the list.
  This narrows the environment only. Files the user can read (keys, token files, `~/.ssh`) stay
  readable, and a file the agent leaves behind (a git hook or filter, a shell profile, a user
  service) can later run with the coordinator's environment. The list stops accidental leakage
  into the agent's output, not a hostile agent. A test that needs a variable outside the list
  does not get it.

Protection in implementation is not hooks. hw-run starts pi, cursor-agent, opencode2, agy, codex
and claude (`HW_RUN_CLIS` in `tools/hw-run/hw_run.py`; codex and claude are ordinary programs since
30.11.2026, ADR 0004: bounded by the roster role `can` — `worker` for implementation, `reviewer` for
review — and, for a claude worker, by the last-resort rule and the ≤10% share of implementation runs
over 7 days, `claude_worker_share` in `hw_scores.py`). codex runs `exec` with
`--dangerously-bypass-approvals-and-sandbox` for implementation and `-s read-only` for review; claude
runs `-p --output-format json` with `--dangerously-skip-permissions` for implementation and
`--permission-mode plan --disallowedTools Edit,Write,NotebookEdit,MultiEdit` for review. The review
sandbox (`bwrap_prefix`) gives Codex and Claude overlays for their own program directories.
Codex can verify model and effort from its events or rollout; Claude verifies the model from its
JSON result but does not request an effort it cannot verify. pi runs with `--no-extensions` and only three builtin extensions
(`PI_BUILTIN_EXTENSIONS` in `hw_run.py`), so the user guards of pi (`orca-pi-agent-guards.ts`,
`pi_jev`) do not load in a hw-run task (audit 19.11.2026, docs/HOOKS_INVENTORY.md §5.7).
cursor-agent has Orca report hooks (fail-open, decide nothing); `deny-dangerous.sh` is not
registered for cursor-agent. OpenCode has an installed Jev plugin as well as Orca report plugins
(docs/HOOKS_INVENTORY.md §3); `hw_run.py:1675-1680` passes no plugin-disabling flag, and
`hw_run.py:1590-1596,2979` constructs the launch environment without an OpenCode-specific plugin
disable setting. This code alone does not establish which plugins the service loads. agy carries
the Orca hook that prints a placeholder decision in advance, plus the Jev route hint. The project rules (AGENTS.md/CLAUDE.md) still apply as instructions.
The protection of implementation is the entry gate (the brief and hw-run's own refusals) and
review afterwards; this does not relax any rule for production, money, customer data or secrets.

**Owner decision (19.11.2026): tools are not cut.** In implementation hw-run does not filter the MCP tools
of the runtime, writing ones included (gbrain, cursor's Google plugins), and agents work without a
sandbox: an agent without these tools loses its purpose. No hiding config and no warning banner is
planned. The boundary stays the entry gate (the brief and hw-run's own refusals), the project rules and
review afterwards, as described above (audit items SEC-01, SEC-02).

## Task modes

- `--task-mode review` runs inside bwrap (`confinement`: `bwrap_read_only`).
  opencode2 uses `--standalone`; Codex and Claude use their native review flags as described above.
  `--task-mode implementation` runs unwrapped (`execution_contract` and
  `confinement`: `full_access_bypass_flags`).
- `implementation` still needs an explicit `--workdir`; `--write` remains a compatibility alias.
  Explicit review plus `--write` is rejected before launch.
- Every launch checks the role of the launched model (owner 30.11: the limits are the model's — luna
  never reviews, astra is never a workhorse): review needs the `reviewer` role, implementation the
  `worker` role, read from the roster records whose recipe gives the model (by name without the
  provider prefix); no record — the agent's own `can` decides. One predicate everywhere (owner
  decision Б, 30.11): the launch (`_check_route`, also `--plan-only`), the declared review admission
  (`reviewer_refusal` — `--reviews`/`--reviews-author`, the ladder steps, the switch and review-pick
  read the role from the launched model, the paid/fast checks stay on the agent's entry), the hint and
  the substitution (`route_allowed` with `model=`). Codex and Claude must also have the role in their
  own roster entry (ADR 0004); another carrier of the model cannot supply it. A missing reviewer role,
  or a missing worker role on a Codex or Claude route, is an error (rc 2) before the sandbox and job
  folder. Other implementation routes without `worker` warn, but hints and substitutions do not
  offer them. A version probe (`models --probe`) checks no model role and is not a job:
  it runs in an empty read-only folder with private state. `--agent` only narrows the route.
- The coordinator must first verify the existing task, exact owner, isolated worktree, allowed
  changes, baseline/rollback, and resource admission. A pathname does not prove ownership. Do not
  launch concurrent writers on the same entity.

Implementation may edit only its assigned scope. It does not authorize orders, payments,
credentials, access/security changes, destructive cleanup, or production publication outside
existing permissions. A blocked job does not justify another writer or repeated paid probes.

### Пустое завершение: один автоповтор и шаблон задания

Если implementation-задание в git-рабочей папке кончилось ответом-отказом без изменения кода
(`premature_finish`: rc 0, HEAD и не-тестовые файлы на месте, маркер отказа в начале ответа,
прошло меньше `HW_RUN_PREMATURE_MAX_S`, по умолчанию 900 с), hw-run один раз повторяет его
с дополненным промптом; квитанция задания (`request.json`) не переписывается, первая попытка
переезжает в `attempt-1/` вместе с промптом повтора, итог несёт `attempts`. Повтор идёт на
ступень выше: следующий уровень усилия той же модели (явный `--effort` поднимается так же,
итог отмечается `effort_escalated`), без ступени — следующая связка лестницы типа
(механизм `scoring.ladder`/suggest); нет и её — повтор той же связкой. Второй пустой
финал — `failed`, решает координатор. Частичная работа (HEAD или дерево изменились, а
начало ответа сообщает о частичности или отказе, честного блокера нет) — статус `partial`
с причиной `self_reported_partial`, без автоповтора. Честный блокер с доказательством (`Блокер: файл:строка |
команда` и вывод рядом) даёт `reason: blocked` без повтора. Review и не-git workdir детектор
не трогает; git читается с выключенными fsmonitor/хуками/textconv — после агента папка
недоверенная. Диф и начало прошлого ответа в промпте повтора проходят очистку секретов.
Брифы заданий пишутся по шаблону `tools/hw-run/templates/task-brief.md`.

## Review and acceptance

Read `request.json` for requested task mode and the `confinement` actually applied. Result tool paths are reported observations, not an exhaustive filesystem
audit. After implementation, the coordinator compares the actual diff with the assigned scope, runs
applicable tests and obtains independent exact-diff review. Live deployment is separate. Record
source/tests, installation, actual model/effort, and useful-task acceptance separately. No live
provider acceptance has been established for this proposal.

## Narrow installation and recovery

`install/install_hw_run.py` defaults to dry-run. Only after review and canonical merge may it
create the missing `~/.local/bin/hw-run` link to the exact reviewed, clean source commit. It does
not touch hooks/settings/services/credentials and refuses a different existing file/link. Retain the
source checkout at that commit. Its payload list includes the vendored skill.

The exclusive preimage receipt is fsynced before mutation. Complete result JSON is published
atomically without overwriting evidence. Failed publication/durability removes only the exact
newly-published result inode and the exact link created by that invocation. The valid preimage
remains. On any ambiguous failure reconcile link and receipts; do not blindly rerun or overwrite
another owner's recovery.

### Exact effort is an acceptance criterion

The 2026-10-27 synthetic implementation canary passed its code tests and reported `glm-5.3-flash`,
but requested `medium` was reported as `high`. Pi's `clampThinkingLevel` moves an unsupported level
upward. The levels in the roster `efforts` map are now the only accepted ones, per model; an
unlisted level is refused before job creation or launch (replacing the earlier hard-coded list for
one provider/model).

Receipts separate `requested_effort`, `native_effort_token`, `observed_effort` and `effort_match`
(`null` means unspecified/unverified, never PASS). A successful response with an explicit or default
level whose observed value is different or missing becomes `effort_mismatch`/`effort_unverified`
(pi, opencode2), `model_mismatch`/`model_unverified` (cursor-agent, where the level is in the model
id), preserving the actual output and changed-file evidence. Code implementation, model, effort,
installation, and live acceptance remain distinct statuses.

### Process termination and private job state

The CLI handles SIGTERM as a supervisor termination request: it stops its own provider process group
and publishes a failed `terminated` receipt before exiting. This does not claim recovery from
SIGKILL or host failure; embedders using the Python API remain responsible for their host's signal
lifecycle. New job state directories use 0700 and newly written receipts/output/locks use 0600
independently of umask. An existing nonprivate, foreign-owned or symlink job root is refused, not
recursively chmodded or silently migrated. Historical state is not modified by this release; use a
newly allocated private task state root or an explicitly reviewed state migration, not a permission
bypass.

### Codex catalog note

For reference only (hw-run does not start codex): `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6.1-astra`
take levels `low` to `ultra` in the codex catalog (coordinator, 28.10). `gpt-5.3-codex-spark` left
the ChatGPT-account catalog on 28.10 (`400 model_not_found`); its roster entry is removed.

## pi under hw-run (28.10)

pi is started with `--no-extensions -e builtin:mcp -e builtin:codemode -e builtin:tool-search` and
`--tools read,grep,find,ls,bash,edit,write,codemode`. Reason: the discovered lane guard
(`pi_jev.ts`) blocks every non-read bash call in a tree without `GUARD_POLICY.json`, and
the `JEV_PI` switch does not lift that; MCP servers default to codemode exposure, so `codemode` must be in
`--tools`. The global guard and `~/.pi` stay untouched for other pi runs.
