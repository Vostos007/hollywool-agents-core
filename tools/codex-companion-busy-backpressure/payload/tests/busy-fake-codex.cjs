#!/usr/bin/env node
// Local protocol fixture: no network, credentials, model or MCP dependency.
const fs = require("node:fs");
const readline = require("node:readline");
const args = process.argv.slice(2);
if (args[0] === "--version" || args.includes("--help")) {
  console.log("codex-cli bounded-fake");
  process.exit(0);
}
if (args[0] !== "app-server") process.exit(2);
const startTicks = fs.readFileSync("/proc/self/stat", "utf8").split(") ")[1].split(" ")[19];
function event(kind, extra = {}) {
  fs.appendFileSync(process.env.BUSY_EVENTS, JSON.stringify({
    event: kind, pid: process.pid, ppid: process.ppid, start_ticks: startTicks,
    monotonic_ns: process.hrtime.bigint().toString(), ...extra
  }) + "\n");
}
event("server-start");
process.on("exit", (code) => event("server-exit", { code }));
process.on("SIGTERM", () => process.exit(0));
const threads = new Map();
const turns = new Map();
const subscriptions = new Set();
let nextThread = 0;
const send = (message) => process.stdout.write(JSON.stringify(message) + "\n");
function complete(id, status = "completed") {
  const turn = turns.get(id);
  if (!turn) return;
  clearInterval(turn.timer);
  turns.delete(id);
  if (status === "completed") send({ method: "item/completed", params: {
    threadId: turn.threadId, turnId: id,
    item: { type: "agentMessage", id: "msg_" + id, text: "preserved:" + turn.prompt, phase: "final_answer" }
  }});
  event("turn-completed", { thread_id: turn.threadId, turn_id: id, status });
  send({ method: "turn/completed", params: { threadId: turn.threadId, turn: { id, status, items: [] } } });
}
const rl = readline.createInterface({ input: process.stdin });
rl.on("line", (line) => {
  const message = JSON.parse(line);
  if (message.id === undefined) return;
  const params = message.params || {};
  event("rpc-request", { request_id: message.id, method: message.method, params });
  let result = {};
  switch (message.method) {
    case "initialize": result = { userAgent: "bounded-fake" }; break;
    case "config/read": result = { config: { model_provider: "local", model_providers: { local: { requires_openai_auth: false } } } }; break;
    case "account/read": result = { account: null, requiresOpenaiAuth: false }; break;
    case "thread/start": {
      const id = "thr_" + process.pid + "_" + (++nextThread);
      const thread = { id, name: null, ephemeral: !!params.ephemeral, status: { type: "idle" }, turns: [] };
      threads.set(id, thread); subscriptions.add(id);
      event("thread-start", { thread_id: id });
      result = { thread }; break;
    }
    case "thread/name/set": threads.get(params.threadId).name = params.name; break;
    case "thread/list": result = { data: [...threads.values()], nextCursor: null }; break;
    case "thread/read": {
      const reply = () => {
        if (params.includeTurns === true) send({ method: "deprecationNotice", params: {
          summary: "Full-history hydration is deprecated for paginated threads.", details: null
        }});
        event("read-reply", { request_id: message.id, thread_id: params.threadId });
        send({ id: message.id, result: { thread: threads.get(params.threadId) } });
      };
      const delays = fs.existsSync(process.env.BUSY_READ_DELAYS)
        ? JSON.parse(fs.readFileSync(process.env.BUSY_READ_DELAYS, "utf8")) : {};
      const delayMs = delays[params.threadId] || 0;
      delayMs ? setTimeout(reply, delayMs) : reply();
      return;
    }
    case "thread/unsubscribe": {
      const existed = subscriptions.delete(params.threadId);
      event("unsubscribe", { thread_id: params.threadId });
      result = { status: existed ? "unsubscribed" : "notSubscribed" }; break;
    }
    case "turn/start": {
      const threadId = params.threadId;
      const id = "turn_" + threadId;
      const prompt = params.input?.[0]?.text || "";
      send({ id: message.id, result: { turn: { id, status: "inProgress", items: [] } } });
      send({ method: "turn/started", params: { threadId, turn: { id, status: "inProgress", items: [] } } });
      event("turn-start", { thread_id: threadId, turn_id: id });
      const deadline = Date.now() + 4000;
      const timer = setInterval(() => {
        if (fs.existsSync(process.env.BUSY_RELEASE) || Date.now() > deadline) complete(id);
      }, 10);
      turns.set(id, { threadId, prompt, timer });
      return;
    }
    case "turn/interrupt": complete(params.turnId, "interrupted"); break;
    default: send({ id: message.id, error: { code: -32601, message: "unknown method" } }); return;
  }
  send({ id: message.id, result });
});
rl.on("close", () => process.exit(0));
