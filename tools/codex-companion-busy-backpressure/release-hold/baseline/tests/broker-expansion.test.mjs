import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = fileURLToPath(new URL("..", import.meta.url));
const EVIDENCE = process.env.BUSY_EVIDENCE_DIR || path.join(ROOT, "evidence", "busy");
fs.mkdirSync(EVIDENCE, { recursive: true });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(predicate, limit = 2500) {
  const end = Date.now() + limit;
  while (Date.now() < end) { if (predicate()) return true; await delay(10); }
  return !!predicate();
}
function identity(pid) {
  try { const s = fs.readFileSync(`/proc/${pid}/stat`, "utf8").split(") ")[1].split(" "); return { ticks: s[19], state: s[0] }; }
  catch { return null; }
}
function alive(pid, ticks) { const s = identity(pid); return s?.ticks === ticks && s.state !== "Z"; }
function child(command, args, options) {
  const proc = spawn(command, args, { ...options, stdio: ["ignore", "pipe", "pipe"] });
  const ticks = identity(proc.pid)?.ticks;
  let stdout = "", stderr = "";
  proc.stdout.on("data", (b) => { stdout += b; });
  proc.stderr.on("data", (b) => { stderr += b; });
  const finished = new Promise((resolve) => proc.once("exit", (code, signal) => resolve({ pid: proc.pid, ticks, code, signal, stdout, stderr })));
  return { proc, ticks, finished, output: () => stdout };
}
async function rpc(endpoint) {
  const socket = net.createConnection(endpoint);
  await new Promise((resolve, reject) => { socket.once("connect", resolve); socket.once("error", reject); });
  let buffer = "", next = 0;
  const pending = new Map(), notifications = [], sent = [];
  socket.setEncoding("utf8");
  socket.on("data", (chunk) => {
    buffer += chunk;
    while (buffer.includes("\n")) {
      const end = buffer.indexOf("\n"), line = buffer.slice(0, end); buffer = buffer.slice(end + 1);
      const m = JSON.parse(line), p = pending.get(m.id);
      if (p) { pending.delete(m.id); clearTimeout(p.timer); m.error ? p.reject(m.error) : p.resolve(m.result); }
      else if (m.method) notifications.push(m);
    }
  });
  socket.on("close", () => {
    for (const p of pending.values()) { clearTimeout(p.timer); p.reject(new Error("fixture socket closed")); }
    pending.clear();
  });
  const client = { socket, notifications, sent, request(method, params = {}) {
    const id = ++next;
    const result = new Promise((resolve, reject) => {
      const timer = setTimeout(() => { pending.delete(id); reject(new Error("bounded fixture RPC timeout")); }, 2500);
      pending.set(id, { resolve, reject, timer });
    });
    sent.push({ id, method, params });
    socket.write(JSON.stringify({ id, method, params }) + "\n"); return result;
  }};
  await client.request("initialize");
  return client;
}
async function fixture(t, name) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "companion-busy-"));
  for (const sub of ["bin", "home", "codex", "tmp", "data", "work"]) fs.mkdirSync(path.join(dir, sub));
  fs.copyFileSync(path.join(ROOT, "tests/busy-fake-codex.cjs"), path.join(dir, "bin/codex"));
  fs.chmodSync(path.join(dir, "bin/codex"), 0o755);
  const events = path.join(dir, "events.jsonl"), release = path.join(dir, "release"), endpoint = path.join(dir, "broker.sock");
  const readDelays = path.join(dir, "read-delays.json");
  const env = { PATH: path.join(dir, "bin") + ":" + path.dirname(process.execPath) + ":/usr/bin:/bin",
    HOME: path.join(dir, "home"), CODEX_HOME: path.join(dir, "codex"), TMPDIR: path.join(dir, "tmp"),
    CLAUDE_PLUGIN_DATA: path.join(dir, "data"), BUSY_EVENTS: events, BUSY_RELEASE: release, BUSY_READ_DELAYS: readDelays,
    CODEX_COMPANION_APP_SERVER_ENDPOINT: "unix:" + endpoint };
  const cwd = path.join(dir, "work"), workers = [], sockets = [];
  const broker = child(process.execPath, [path.join(ROOT, "plugins/codex/scripts/app-server-broker.mjs"), "serve", "--endpoint", "unix:" + endpoint, "--cwd", cwd], { cwd, env });
  const witness = child(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { cwd, env });
  const readEvents = () => fs.existsSync(events) ? fs.readFileSync(events, "utf8").trim().split("\n").filter(Boolean).map(JSON.parse) : [];
  const starts = () => readEvents().filter((x) => x.event === "server-start");
  const run = (mode, ...args) => {
    const c = child(process.execPath, [path.join(ROOT, "tests/busy-worker.mjs"), mode, cwd, ...args], { cwd, env });
    workers.push(c); return c;
  };
  t.after(async () => {
    fs.writeFileSync(release, "release");
    for (const s of sockets) s.destroy();
    const results = await Promise.all(workers.map((w) => Promise.race([w.finished, delay(5000).then(() => null)])));
    for (const c of workers) if (alive(c.proc.pid, c.ticks)) c.proc.kill("SIGTERM");
    if (alive(broker.proc.pid, broker.ticks)) broker.proc.kill("SIGTERM");
    await Promise.race([broker.finished, delay(3000)]);
    const serverIdentities = starts();
    assert.equal(await waitFor(() => serverIdentities.every((s) => !alive(s.pid, s.start_ticks))), true, "owned fake backend survived teardown");
    const witnessPreserved = alive(witness.proc.pid, witness.ticks);
    if (witnessPreserved) witness.proc.kill("SIGTERM");
    await witness.finished;
    const journal = readEvents(), ends = journal.filter((x) => x.event === "server-exit");
    const owned = [
      { role: "broker", pid: broker.proc.pid, start_ticks: broker.ticks },
      { role: "witness", pid: witness.proc.pid, start_ticks: witness.ticks },
      ...workers.map((w) => ({ role: "worker", pid: w.proc.pid, start_ticks: w.ticks })),
      ...serverIdentities.map((s) => ({ role: "fake-app-server", pid: s.pid, start_ticks: s.start_ticks }))
    ];
    await waitFor(() => owned.every((p) => !alive(p.pid, p.start_ticks)));
    const receipt = { name, root: dir, broker: { pid: broker.proc.pid, start_ticks: broker.ticks },
      servers_started: serverIdentities, servers_exited: ends, worker_results: results,
      owned_identities: owned,
      witness_preserved_across_broker_teardown: witnessPreserved,
      owned_live_after_cleanup: owned.filter((p) => alive(p.pid, p.start_ticks)), journal };
    fs.writeFileSync(path.join(EVIDENCE, name + ".json"), JSON.stringify(receipt, null, 2) + "\n");
    assert.equal(witnessPreserved, true, "broker teardown killed an unrelated fixture");
    assert.equal(ends.length, serverIdentities.length, "starts and exits are not balanced");
    assert.deepEqual(receipt.owned_live_after_cleanup, [], "owned fixture identities survived cleanup");
  });
  assert.equal(await waitFor(() => fs.existsSync(endpoint)), true, "broker never listened");
  return { dir, env, endpoint, readEvents, starts, run, release: () => fs.writeFileSync(release, "release"),
    delayReads: (values) => fs.writeFileSync(readDelays, JSON.stringify(values)),
    lease: async () => { const c = await rpc(endpoint); sockets.push(c.socket); return c; } };
}

test("busy broker rejects overlapping expansion without a second app-server", async (t) => {
  const f = await fixture(t, "overlap");
  const first = f.run("turn");
  assert.equal(await waitFor(() => f.readEvents().some((x) => x.event === "turn-start")), true);
  const second = f.run("turn");
  assert.equal(await waitFor(() => second.proc.exitCode !== null || f.starts().length > 1), true);
  assert.equal(f.starts().length, 1, "BROKER_BUSY expanded into an additional direct app-server");
  const rejected = JSON.parse((await second.finished).stdout.trim());
  assert.equal(rejected.rpcCode, -32001);
  assert.equal(first.proc.exitCode, null, "existing turn was stopped");
  f.release();
  assert.equal(JSON.parse((await first.finished).stdout.trim()).result.status, 0);
  const later = f.run("turn");
  assert.equal(JSON.parse((await later.finished).stdout.trim()).result.status, 0);
  assert.equal(f.starts().length, 1, "capacity was not reusable on the existing backend");
});

test("readback during active work uses the existing backend and preserves output", async (t) => {
  const f = await fixture(t, "readback");
  const first = f.run("turn");
  assert.equal(await waitFor(() => f.readEvents().some((x) => x.event === "turn-start")), true);
  const active = f.readEvents().find((x) => x.event === "turn-start");
  const reader = f.run("read");
  const result = JSON.parse((await reader.finished).stdout.trim());
  assert.equal(f.starts().length, 1, "readback created an extra direct backend");
  assert.equal(result.result.id, active.thread_id);
  const status = await f.lease();
  assert.equal((await status.request("thread/read", { threadId: active.thread_id, includeTurns: false })).thread.id, active.thread_id);
  status.socket.end();
  f.release();
  const completed = JSON.parse((await first.finished).stdout.trim()).result;
  assert.equal(completed.status, 0);
  assert.equal(completed.finalMessage, "preserved:bounded task");
});

test("idle full-history read keeps deprecationNotice on its requesting socket", async (t) => {
  const f = await fixture(t, "idle-notice");
  const reader = await f.lease(), observer = await f.lease();
  const thread = (await reader.request("thread/start", { ephemeral: true })).thread;
  const result = await reader.request("thread/read", { threadId: thread.id, includeTurns: true });
  assert.equal(result.thread.id, thread.id);
  assert.equal(reader.notifications.filter((m) => m.method === "deprecationNotice").length, 1,
    "idle read lost its request-scoped deprecationNotice");
  assert.equal(observer.notifications.length, 0, "notice leaked to another idle socket");
  assert.equal(f.starts().length, 1);
});

test("concurrent bypass excludes full history, auth, config and unknown read options", async (t) => {
  const f = await fixture(t, "unsafe-reads");
  const active = await f.lease(), reader = await f.lease();
  const threadId = (await active.request("thread/start", { ephemeral: true })).thread.id;
  await active.request("turn/start", { threadId, input: [{ type: "text", text: "bounded task" }] });
  const unsafe = [
    ["thread/read", { threadId, includeTurns: true }],
    ["thread/read", { threadId }],
    ["thread/read", { threadId, includeTurns: false, unknownOption: true }],
    ["account/read", { refreshToken: false }],
    ["account/read", { refreshToken: true }],
    ["config/read", { includeLayers: false }],
    ["thread/list", { limit: 101 }],
    ["thread/list", { limit: 20, unknownOption: true }]
  ];
  const countBefore = f.readEvents().filter((e) => e.event === "rpc-request").length;
  for (const [method, params] of unsafe) await assert.rejects(reader.request(method, params),
    (error) => error.code === -32001, `${method} unexpectedly bypassed the active turn`);
  assert.equal(f.readEvents().filter((e) => e.event === "rpc-request").length, countBefore,
    "excluded reads reached the upstream backend");
  assert.equal(active.notifications.some((m) => m.method === "deprecationNotice"), false);
  f.release();
  assert.equal(await waitFor(() => active.notifications.some((m) => m.method === "turn/completed")), true);
  assert.equal(f.starts().length, 1);
});

test("delayed reordered reads isolate identical downstream IDs and preserve active output", async (t) => {
  const f = await fixture(t, "reordered-ids");
  const owner = await f.lease();
  const leftId = (await owner.request("thread/start", { ephemeral: true })).thread.id;
  const rightId = (await owner.request("thread/start", { ephemeral: true })).thread.id;
  const first = f.run("turn");
  assert.equal(await waitFor(() => f.readEvents().some((e) => e.event === "turn-start")), true);
  const left = await f.lease(), right = await f.lease(), order = [];
  f.delayReads({ [leftId]: 350, [rightId]: 20 });
  const slow = left.request("thread/read", { threadId: leftId, includeTurns: false })
    .then((result) => { order.push("left"); return result; });
  assert.equal(await waitFor(() => f.readEvents().some((e) => e.event === "rpc-request" &&
    e.method === "thread/read" && e.params.threadId === leftId)), true);
  const fast = right.request("thread/read", { threadId: rightId, includeTurns: false })
    .then((result) => { order.push("right"); return result; });
  assert.equal(left.sent.at(-1).id, right.sent.at(-1).id, "downstream IDs did not collide in this test");
  f.release();
  const [leftResult, rightResult] = await Promise.all([slow, fast]);
  assert.deepEqual(order, ["right", "left"]);
  assert.equal(leftResult.thread.id, leftId);
  assert.equal(rightResult.thread.id, rightId);
  const requests = f.readEvents().filter((e) => e.event === "rpc-request" && e.method === "thread/read");
  assert.equal(new Set(requests.map((e) => e.request_id)).size, 2, "upstream IDs collided");
  assert.deepEqual(f.readEvents().filter((e) => e.event === "read-reply").map((e) => e.thread_id), [rightId, leftId]);
  assert.equal(left.notifications.length, 0);
  assert.equal(right.notifications.length, 0);
  const completed = JSON.parse((await first.finished).stdout.trim()).result;
  assert.equal(completed.status, 0);
  assert.equal(completed.finalMessage, "preserved:bounded task");
  assert.equal(f.starts().length, 1);
});

test("interrupt does not acquire a new expansion slot", async (t) => {
  const f = await fixture(t, "interrupt");
  const first = f.run("turn");
  assert.equal(await waitFor(() => f.readEvents().some((x) => x.event === "turn-start")), true);
  const active = f.readEvents().find((x) => x.event === "turn-start");
  const control = f.run("interrupt", active.thread_id, active.turn_id);
  assert.equal(JSON.parse((await control.finished).stdout.trim()).result.interrupted, true);
  assert.equal(JSON.parse((await first.finished).stdout.trim()).result.turn.status, "interrupted");
  assert.equal(f.starts().length, 1);
});

test("socket final-owner cleanup runs while another turn is active", async (t) => {
  const f = await fixture(t, "cleanup");
  const lease = await f.lease();
  const idle = (await lease.request("thread/start", { ephemeral: true })).thread.id;
  const first = f.run("turn");
  assert.equal(await waitFor(() => f.readEvents().some((x) => x.event === "turn-start")), true);
  lease.socket.end();
  assert.equal(await waitFor(() => f.readEvents().some((x) => x.event === "unsubscribe" && x.thread_id === idle)), true);
  assert.equal(first.proc.exitCode, null);
  assert.equal(f.starts().length, 1);
  f.release();
  assert.equal(JSON.parse((await first.finished).stdout.trim()).result.status, 0);
});
