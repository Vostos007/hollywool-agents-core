// Jev-сторож для pi (шаг 3 docs/JEV_SYSTEM_ONE.md): до bash-команды — guard,
// до записи RESULT.md — self_check против критериев наряда. Ключ Jev расширение
// не держит: python-подпроцесс с флагом --keyed сам делает ОДИН перезапуск под
// обёрткой (jev/keyed.py, наряд jev-shared-key) — ключ получает только этот
// доверенный процесс, не исполнитель. Ошибки подпроцессов не блокируют работу
// (fail-open), но каждый пропуск виден одной строкой в stderr.
//
// Наряд unit1_common_guard: bash-команда сначала проходит ОБЯЗАТЕЛЬНЫЙ сторож
// полосы `hooks/no_hidden_agents.py` (тот же файл, что у Claude и Codex) —
// детерминированный, без модели и ключа, fail-closed. Советник Jev — отдельный
// вызов ПОСЛЕ и его сбой не может отключить обязательный сторож.
// Выключатели: JEV_PI=off гасит советника, самопроверку и маршрут, но НЕ сторож
// полосы; JEV_ROUTE=off гасит только маршрут. Без зависимостей: встроенные
// модули Node.

function agentsHome(): string {
  if (process.env.AGENTS_HOME) return process.env.AGENTS_HOME
  try {
    // Сам файл лежит в <repo>/orchestration/jev/; симлинк из ~/.pi разрешаем.
    const fs = require("fs")
    const path = require("path")
    return path.resolve(fs.realpathSync(__filename), "..", "..", "..")
  } catch {
    return process.cwd()
  }
}

function runPythonDetailed(args: string[], opts: { input?: string; timeout: number; env?: NodeJS.ProcessEnv }): { value: any | null; rc: number | null } {
  const { spawnSync } = require("child_process")
  const env = { ...process.env, ...opts.env }
  delete env.OPENROUTER_API_KEY
  delete env.JEV_KEYED
  let r: any
  try {
    r = spawnSync("python3", ["-m", ...args], {
      cwd: agentsHome(), timeout: opts.timeout, input: opts.input,
      encoding: "utf8", env,
    })
  } catch (error) {
    console.error("[jev-pi] подпроцесс проверки политики не запущен:",
      error instanceof Error ? error.message : error)
    return { value: null, rc: null }
  }
  const rc = r.error ? null : (typeof r.status === "number" ? r.status : null)
  if (r.error || r.status !== 0 || !r.stdout) {
    console.error("[jev-pi] подпроцесс не удался, пропуск (fail-open):",
      (r.error && r.error.message) || `rc=${r.status}`)
    return { value: null, rc }
  }
  try {
    return { value: JSON.parse(r.stdout), rc }
  } catch {
    console.error("[jev-pi] ответ не JSON, пропуск (fail-open)")
    return { value: null, rc }
  }
}

function runPython(args: string[], opts: { input?: string; timeout: number; env?: NodeJS.ProcessEnv }): any | null {
  return runPythonDetailed(args, opts).value
}

function runHardGuard(payload: any): { rc: number; stderr: string } {
  // Обязательный no-bypass сторож полосы: rc 2 — запрет; иной не-0 — fail-closed
  // (не смог решить — команда не выполняется). Советник Jev идёт отдельным
  // вызовом и на этот вердикт не влияет.
  const { spawnSync } = require("child_process")
  const path = require("path")
  // Наряд lanes-B (B4, аудит §1 правило 7): сторож один на всех клиентов —
  // резолвим установленную ссылку ~/.agents/hooks/ (канон), а не путь чекаута
  // этого плагина; чекаут — запасной, если ссылки нет.
  const fs = require("fs")
  const os = require("os")
  const installed = path.join(os.homedir(), ".agents", "hooks", "no_hidden_agents.py")
  let guard: string
  try {
    guard = fs.existsSync(installed)
      ? installed
      : path.join(agentsHome(), "hooks", "no_hidden_agents.py")
  } catch {
    guard = path.join(agentsHome(), "hooks", "no_hidden_agents.py")
  }
  const r = spawnSync("python3", [guard], {
    cwd: agentsHome(), timeout: 8000,
    input: JSON.stringify(payload), encoding: "utf8",
  })
  return {
    rc: r.error ? -1 : (typeof r.status === "number" ? r.status : -1),
    stderr: String(r.stderr || ""),
  }
}

function policyWriteTarget(target: unknown): boolean {
  if (typeof target !== "string" || !target) return false
  const path = require("path")
  const fs = require("fs")
  let resolved = path.resolve(process.cwd(), target)
  try {
    if (fs.existsSync(resolved)) resolved = fs.realpathSync(resolved)
    else resolved = fs.realpathSync(path.dirname(resolved)) + path.sep + path.basename(resolved)
  } catch { /* lexical normalization still catches ordinary and ./ paths */ }
  const parts = resolved.split(path.sep).filter(Boolean)
  for (let i = 0; i < parts.length - 2; i++) {
    if (parts[i] === ".agent" && parts[i + 1] === "artifacts" &&
        (parts[i + 2] === "GUARD_POLICY.json" || parts[i + 2] === "GUARD_POLICY.sha256")) return true
  }
  return false
}

function jevOff(): boolean {
  return String(process.env.JEV_PI || "").toLowerCase() === "off"
}

function briefBeside(resultPath: string): string | null {
  const fs = require("fs")
  const path = require("path")
  const dir = path.dirname(resultPath)
  try {
    const exact = path.join(dir, "НАРЯД.md")
    if (fs.existsSync(exact)) return path.resolve(exact)
    const brief = fs.readdirSync(dir).find((f: string) => /^BRIEF_.*\.md$/.test(f))
    // Абсолютный путь: python-подпроцесс открывает наряд из другого cwd
    // (наряд jev-astra-fixes, review D: относительный путь терялся).
    return brief ? path.resolve(path.join(dir, brief)) : null
  } catch {
    return null
  }
}

// Порог самопроверки: зеркало rules.SELF_CHECK_THRESHOLD (orchestration/jev/rules.py);
// строки self_check порог не несут, поэтому текст совета берёт его отсюда.
const SELF_CHECK_THRESHOLD = 6

// Наряд l139 п.5: без политики или при её недоступности пропускаем только
// минимальный набор чтения; неизвестная команда блокируется (fail-closed).
const READ_ONLY_RE = new RegExp(
  "^(git (status|log|diff|show|fetch|rev-parse)\\b|ls\\b|cat\\b|rg\\b|sed -n\\b" +
  "|python3 -m pytest\\b|pytest\\b|node --check\\b)[^;`$|&<>\\n\\r]*$")
const READ_ONLY_WRITE_RE = /^sed\b(?! -n ["']?\d*(?:,\d+)?p["']?(?:\s+(?!-)[^\s]+)*$)|\bsed\b.*(?:\s-i(?:\S|\s|$)|\s--in-place\b|\bw\s+)|\bgit\s+(?:diff|show|log)\b.*--output(?:=|\s)|\brg\b.*--(?:pre|hostname-bin)(?:=|\s|$)/

function lanePolicyExists(): boolean {
  const fs = require("fs")
  const path = require("path")
  let base = path.resolve(process.cwd())
  for (;;) {
    try {
      if (fs.existsSync(path.join(base, ".agent", "artifacts", "GUARD_POLICY.json"))) return true
      if (fs.existsSync(path.join(base, ".git"))) return false
    } catch {
      return true
    }
    const parent = path.dirname(base)
    if (parent === base) return false
    base = parent
  }
}

// Наряд jev-advisor: Jev — советник, не блокер. Единственный канал довести текст
// до агента из tool_call без блокировки у pi нет — совет идёт в stderr и в
// .agent/artifacts/JEV_ADVICE.log дерева полосы.
function advise(line: string): void {
  console.error(`[jev-pi] ${line}`)
  try {
    const fs = require("fs")
    const path = require("path")
    const dir = path.join(process.cwd(), ".agent", "artifacts")
    fs.mkdirSync(dir, { recursive: true })
    fs.appendFileSync(path.join(dir, "JEV_ADVICE.log"), `${new Date().toISOString()} ${line}\n`)
  } catch { /* stderr уже донёс совет */ }
}

function gitDiff(cwd: string): string | null {
  // Снимок сдачи — работа ветки, не разница с текущим main (наряд jev-advisor,
  // п.3): `git diff origin/main...` — три точки, от общей базы до рабочего
  // дерева (незакоммиченные правки входят), чужие коммиты ушедшего вперёд main
  // не попадают; новые untracked-файлы — кусками
  // `git diff --no-index /dev/null <file>` (rc 1 у --no-index значит «есть
  // различия», это норма, индекс не трогаем).
  const { spawnSync } = require("child_process")
  const base = spawnSync("git", ["diff", "origin/main...HEAD"], { cwd, encoding: "utf8", timeout: 30000 })
  if (base.error || base.status !== 0) return null
  let diff: string = base.stdout || ""
  // Незакоммиченные правки рабочего дерева: HEAD против дерева (общая база
  // уже учтена выше, повторно main не трогаем).
  const wt = spawnSync("git", ["diff", "HEAD"], { cwd, encoding: "utf8", timeout: 30000 })
  if (wt.error || wt.status !== 0) return null
  diff += wt.stdout || ""
  const status = spawnSync("git", ["status", "--porcelain", "-uall"],
    { cwd, encoding: "utf8", timeout: 30000 })
  if (status.error || status.status !== 0) return null
  for (const line of (status.stdout || "").split("\n")) {
    if (!line.startsWith("?? ")) continue
    const file = line.slice(3).trim().replace(/^"|"$/g, "")
    if (!file) continue
    const one = spawnSync("git", ["diff", "--no-index", "--", "/dev/null", file],
      { cwd, encoding: "utf8", timeout: 30000 })
    if (one.error || (one.status !== 0 && one.status !== 1)) return null
    diff += one.stdout || ""
  }
  return diff
}

// Форма строки самопроверки (наряд jev-shared-key п.5): n — целое, score —
// число или null (degraded-строки несут null), ok/degraded — bool.
function wellFormedRow(c: any): boolean {
  return c !== null && typeof c === "object" &&
    Number.isInteger(c.n) &&
    (typeof c.score === "number" || c.score === null) &&
    typeof c.ok === "boolean" && typeof c.degraded === "boolean"
}

export default function (pi: any): void {
  pi.on("tool_call", (event: any) => {
    try {
      if (event && (event.toolName === "write" || event.toolName === "edit") &&
          policyWriteTarget(event.input?.path)) {
        return {
          block: true,
          reason: "Политика полосы принадлежит lane up; запись или правка GUARD_POLICY.json/отпечатка запрещена.",
        }
      }
      if (event && event.toolName === "bash" && typeof event.input?.command === "string") {
        const hard = runHardGuard({ toolName: event.toolName, input: event.input })
        if (hard.rc === 2) {
          return {
            block: true,
            reason: `Сторож полосы: ${hard.stderr.trim() || "команда запрещена"}. Запиши строку в LEDGER.md полосы и спроси координатора; команду не выполняй.`,
          }
        }
        if (hard.rc !== 0) {
          console.error(`[jev-pi] сторож полосы не отработал (rc=${hard.rc}) — пропуск запрещён (fail-closed)`)
          return {
            block: true,
            reason: `Сторож полосы не отработал (rc ${hard.rc}) — команда не выполнена. Запиши строку в LEDGER.md и спроси координатора.`,
          }
        }
        // Deny-правила GUARD_POLICY.json наряда — детерминированный запрет, не совет.
        // Идут ДО выключателя JEV_PI=off: он гасит советника, не политику полосы.
        const policyRun = runPythonDetailed(
          ["orchestration.jev.guard", `--command=${event.input.command}`, "--policy-only",
            "--cwd", process.cwd()],
          { timeout: 8000 })
        if (policyRun.value && (policyRun.value.block === true || policyRun.value.invalid === true)) {
          return {
            block: true,
            reason: `Политика полосы (GUARD_POLICY.json): ${policyRun.value.reason}. Команду не выполняй; запиши строку в LEDGER.md полосы и спроси координатора.`,
          }
        }
        const policyUnavailable = !policyRun.value || typeof policyRun.value !== "object" ||
          typeof policyRun.value.block !== "boolean" ||
          typeof policyRun.value.noul !== "number" || typeof policyRun.value.reason !== "string" ||
          policyRun.value.degraded !== false
        const policyAbsent = policyRun.value?.policy_present === false
        if (policyUnavailable || policyAbsent) {
          const cause = `python rc ${policyRun.rc === null ? "?" : policyRun.rc}`
          if (lanePolicyExists()) {
            return {
              block: true,
              reason: `Политика полосы есть (.agent/artifacts/GUARD_POLICY.json), но не проверена (${cause}): ${event.input.command}. Команду не выполнять; спроси координатора.`,
            }
          }
          if (!READ_ONLY_RE.test(event.input.command) ||
              READ_ONLY_WRITE_RE.test(event.input.command)) {
            return {
              block: true,
              reason: `Политика полосы не проверена (${cause}), команда не из списка разрешённого только на чтение: ${event.input.command}. Команду не выполнять; спроси координатора.`,
            }
          }
          console.error(`[pi-jev] политика не проверена (${cause})`)
        }
        if (jevOff()) return undefined
        const verdict = runPython(
          // --cwd: сторож живёт в agentsHome, политика полосы — в её дереве (21.09).
          ["orchestration.jev.guard", `--command=${event.input.command}`, "--keyed",
            "--cwd", process.cwd()],
          { timeout: 8000 })
        // Наряд jev-advisor: вердикт модели — совет, не запрет. Команда
        // выполняется; жёсткий сторож полосы выше остался без изменений.
        if (verdict && verdict.block === true) {
          advise(`Jev советует (команда выполнена): ${verdict.reason}. При несогласии — координатор решает.`)
        }
        return undefined
      }
      if (jevOff()) return undefined
      const target = String(event?.input?.path || "")
      if (event && (event.toolName === "write" || event.toolName === "edit")
        && target.endsWith("RESULT.md")) {
        const brief = briefBeside(target)
        if (!brief) {
          console.error("[jev-pi] самопроверка не состоялась: наряд не найден рядом с RESULT.md")
          return undefined
        }
        const diff = gitDiff(process.cwd())
        if (diff === null) {
          console.error("[jev-pi] самопроверка не состоялась: git diff не удался")
          return undefined
        }
        if (diff.trim() === "") {
          console.error("[jev-pi] самопроверка не состоялась: дифф пуст")
          return undefined
        }
        // --json обязателен (review A): без него CLI печатает таблицу и
        // JSON.parse всегда падал — самопроверка никогда не блокировала.
        const rows = runPython(
          ["orchestration.jev.self_check", "--brief", brief, "--diff", "-", "--json",
           "--keyed"],
          { input: diff, timeout: 90000 })
        if (!Array.isArray(rows) || rows.length === 0) {
          console.error("[jev-pi] самопроверка не состоялась: в наряде нет нумерованных критериев")
          return undefined
        }
        // Наряд jev-shared-key п.5: строка без формы — самопроверка не состоялась;
        // degraded=true у любой строки — видимый degraded, не блок.
        if (!rows.every(wellFormedRow)) {
          console.error("[jev-pi] самопроверка не состоялась: строки без формы (n/score/ok/degraded)")
          return undefined
        }
        const degradedRows = rows.filter((c: any) => c.degraded === true)
        if (degradedRows.length > 0) {
          console.error(`[jev-pi] самопроверка degraded: критерии ${degradedRows.map((c: any) => c.n).join(", ")} — самопроверка не состоялась`)
          return undefined
        }
        const bad = rows.filter((c: any) => c && c.ok === false)
        // Наряд jev-advisor: RESULT.md пишется всегда; критерии ниже порога —
        // совет с номером, баллом и порогом, не запрет.
        for (const c of bad) {
          advise(`Jev: критерий ${c.n} — ${c.score} из порога ${SELF_CHECK_THRESHOLD} (RESULT.md записан). Почини перед финальной сдачей или сдай честно BLOCKED/NOT-DONE.`)
        }
      }
    } catch (err) {
      console.error("[jev-pi] отказ, пропуск (fail-open):", err instanceof Error ? err.message : err)
    }
    return undefined
  })
  // Наряд jev-skill-route (шаг 4b/J4): маршрут скиллов до старта агента — по
  // первому сообщению пользователя Jev выбирает топ-3 скилла и подсказка
  // дописывается в system prompt. Выключатель отдельный: JEV_ROUTE=off.
  // Подпроцесс с --keyed сам делает ОДИН перезапуск под обёрткой ключа —
  // ключ получает только доверенный процесс, не pi. Любая ошибка/предфильтр/
  // degraded — пропуск (fail-open), видимый строкой в stderr.
  pi.on("before_agent_start", (event: any) => {
    try {
      if (jevOff()) return undefined
      if (String(process.env.JEV_ROUTE || "").toLowerCase() === "off") return undefined
      const prompt = typeof event?.prompt === "string" ? event.prompt : ""
      if (!prompt) return undefined
      const path = require("path")
      const os = require("os")
      const dirs = [path.join(os.homedir(), ".agents/skills"),
        path.join(os.homedir(), ".pi/agent/skills"),
        path.join(process.cwd(), ".agents/skills")]
      const route = runPython(
        ["orchestration.jev.skill_route", "--prompt", "-", "--json", "--keyed"],
        { input: prompt, timeout: 8000, env: { ...process.env, JEV_SKILL_DIRS: dirs.join(":") } })
      if (route && !route.degraded && Array.isArray(route.top)) {
        // Наряд jev-route-advisory (владелец 07.10): маршрут ТОЛЬКО советует строкой в
        // stderr и НИКОГДА не сужает systemPromptOptions.skills — прежний фильтр
        // убирал скиллы по некалиброванному выбору Jev (precision@1 = 2/25) и прятал
        // нужные (диагностика, SEO), оставляя чужие (cursor-*).
        // Наряд jev-skill-router-v2: маршрут отдаёт максимум ОДИН подтверждённый
        // скилл (stage 2) — печатаем победителя с fits (confirm); список скиллов
        // по-прежнему не трогаем.
        if (route.top.length) {
          const [name, p] = route.top[0]
          const fits = typeof route.confirm === "number" ? route.confirm.toFixed(2) : "?"
          console.error(`[jev-pi] скиллы: ${name} (p=${Number(p).toFixed(2)}, fits=${fits}) — совет; список скиллов не меняется`)
        }
      }
      if (route && route.degraded === true) {
        console.error(`[jev-pi] маршрут скиллов degraded: ${route.reason || "jev недоступен"}`)
      }
    } catch (err) {
      console.error("[jev-pi] маршрут скиллов не удался, пропуск (fail-open):",
        err instanceof Error ? err.message : err)
    }
    return undefined
  })
}
