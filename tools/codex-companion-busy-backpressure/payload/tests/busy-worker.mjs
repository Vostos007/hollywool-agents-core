import { runAppServerTurn, findLatestTaskThread, interruptAppServerTurn } from "../plugins/codex/scripts/lib/codex.mjs";
const [mode, cwd, threadId, turnId] = process.argv.slice(2);
try {
  const result = mode === "turn"
    ? await runAppServerTurn(cwd, { prompt: "bounded task", persistThread: true, threadName: "Codex Companion Task held" })
    : mode === "read"
      ? await findLatestTaskThread(cwd)
      : await interruptAppServerTurn(cwd, { threadId, turnId });
  console.log(JSON.stringify({ result }));
} catch (error) {
  console.log(JSON.stringify({ error: error.message, rpcCode: error.rpcCode }));
  process.exitCode = 1;
}
