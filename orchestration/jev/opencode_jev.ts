// Плагин OpenCode (J4, docs/JEV_SYSTEM_ONE.md): маршрут скиллов Jev — на первое
// сообщение пользователя в сессии топ-3 скилла подсказкой в контекст
// (synthetic-часть сообщения, способ API). Подпроцесс CLI с --keyed сам делает
// один перезапуск под обёрткой ключа; ошибки/degraded — пропуск (fail-open) со
// строкой в stderr; JEV_ROUTE=off выключает. Зависимостей нет: тип из
// @opencode-ai/plugin стирается, остальные — builtin Node.
import { spawnSync } from "node:child_process"
import { realpathSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import type { Plugin } from "@opencode-ai/plugin"

const routed = new Set<string>()
function agentsHome(): string {
  // <repo>/orchestration/jev/ — два уровня вверх от realpath этого файла.
  if (process.env.AGENTS_HOME) return process.env.AGENTS_HOME
  try { return resolve(dirname(realpathSync(fileURLToPath(import.meta.url))), "..", "..") }
  catch { return process.cwd() }
}

const plugin: Plugin = ({ directory }) => ({
  "chat.message": async (input, output) => {
    try {
      if (String(process.env.JEV_ROUTE || "").toLowerCase() === "off") return
      if (routed.has(input.sessionID)) return   // только первое сообщение сессии
      routed.add(input.sessionID)
      const prompt = output.parts
        .filter((p: any) => p.type === "text" && typeof p.text === "string")
        .map((p: any) => p.text).join("\n")
      if (!prompt) return
      const dirs = `${process.env.HOME}/.claude/skills:${directory}/.claude/skills`
      const r = spawnSync("python3",
        ["-m", "orchestration.jev.skill_route", "--prompt", "-", "--json", "--keyed"],
        { cwd: agentsHome(), input: prompt, timeout: 8000, encoding: "utf8",
          env: { ...process.env, JEV_SKILL_DIRS: dirs } })
      if (r.error || r.status !== 0 || !r.stdout) {
        console.error("[opencode-jev] подпроцесс не удался, пропуск (fail-open):",
          (r.error && r.error.message) || `rc=${r.status}`)
        return
      }
      const route = JSON.parse(r.stdout)
      if (!Array.isArray(route.top) || !route.top.length) {
        if (route.degraded === true) console.error(`[opencode-jev] маршрут degraded: ${route.reason || "jev недоступен"}`)
        return
      }
      const names = route.top.map((t: any) => String(t[0])).join(", ")
      const probs = route.top.map((t: any) => Number(t[1]).toFixed(2)).join(", ")
      const line = `Jev подсказывает скиллы: ${names} (вероятности ${probs})`
      console.error(`[opencode-jev] ${line}`)
      // id части обязан начинаться с «prt» — иначе SchemaError ядра режет её до сохранения.
      const pid = `prt_jev_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`
      output.parts.push({ id: pid, sessionID: input.sessionID,
        messageID: output.message.id, type: "text", text: line, synthetic: true })
    } catch (err) {
      console.error("[opencode-jev] отказ, пропуск (fail-open):", err instanceof Error ? err.message : err)
    }
  },
})

export default plugin
