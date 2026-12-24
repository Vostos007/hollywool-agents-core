import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import { performance } from "node:perf_hooks";
import { EventEmitter } from "node:events";
import { fileURLToPath, pathToFileURL } from "node:url";

const SOURCE = process.env.AUTH_PROBE_SOURCE ?? path.join(import.meta.dirname, "patched");
const ENDPOINT_ENV = "CODEX_COMPANION_APP_SERVER_ENDPOINT";
const AUTH = {
  chatgpt: { account: { type: "chatgpt", email: "synthetic@example.invalid" }, requiresOpenaiAuth: true },
  apiKey: { account: { type: "apiKey" }, requiresOpenaiAuth: true },
  noAuth: { account: null, requiresOpenaiAuth: false },
  loggedOut: { account: null, requiresOpenaiAuth: true }
};
function read(name) { return fs.readFileSync(path.join(SOURCE, "plugins/codex/scripts", name), "utf8"); }
// These tests compare wall-clock time, so a busy host may spoil an attempt. The whole test is repeated
// unchanged: a constant fault of the product fails every attempt. Tests without a clock run once.
const repeated = (fn, attempts = 20) => async t => {
  for (let attempt = 1; ; attempt++) {
    try { return await fn(t); } catch (error) { if (attempt >= attempts) throw error; }
  }
};
function harness(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "companion-auth-probe-"));
  const clients = [], timers = [], pendingFake = [];
  t.after(() => {
    // Guard cleanup for the intentional red/silent cases, never a live process.
    for (const client of clients) if (!client.exitResolved) {
      try { client.abortConnection(new Error("Owned fixture cleanup")); }
      catch (error) { if (!options.destroyError) throw error; }
    }
    fs.rmSync(root, { recursive: true, force: true });
  });
  const stateDir = path.join(root, "state");
  const stateFile = path.join(stateDir, "broker.json");
  const scriptPath = path.join(root, "release/scripts/app-server-broker.mjs");
  const ready = new Set();
  const calls = { starts: [], direct: 0, rpc: [], ends: 0, destroys: 0, sockets: 0 };
  let activeRpc = null;
  const processEnv = { ...(options.ambientEnv ?? {}) };
  const context = vm.createContext({
    fs, path, URL, fileURLToPath, performance,
    setTimeout: (callback, ms) => {
      const record = { ms, cleared: false, fired: false, id: null };
      record.id = setTimeout(() => { record.fired = true; callback(); }, ms);
      timers.push(record);
      return record.id;
    },
    clearTimeout: id => {
      const record = timers.find(timer => timer.id === id);
      if (record) record.cleared = true;
      clearTimeout(id);
    },
    os: { tmpdir: () => root },
    process: { env: processEnv, execPath: "/synthetic/node", platform: "linux" },
    resolveStateDir: () => stateDir,
    createBrokerEndpoint: dir => path.join(dir, "broker.sock"),
    parseBrokerEndpoint: endpoint => ({ path: endpoint }),
    spawn: (command, args, spawnOptions) => {
      if (command === "codex") { calls.direct++; throw new Error("Unexpected direct backend"); }
      calls.starts.push({ command, args, cwd: spawnOptions.cwd });
      if (options.spawnError) throw Object.assign(new Error("Synthetic spawn failure"), { code: options.spawnError });
      ready.add(args[args.indexOf("--endpoint") + 1]);
      return { pid: 4000 + calls.starts.length, unref() {} };
    },
    BROKER_ENDPOINT_ENV: ENDPOINT_ENV,
    DEFAULT_CLIENT_INFO: {}, DEFAULT_CAPABILITIES: {},
    binaryAvailable: command => ({ available: command !== "codex" || !options.binaryMissing, detail: "synthetic availability" }),
    resolveWorkspaceRoot: cwd => cwd,
    getConfig: () => ({ stopReviewGate: true }),
    net: {
      createConnection: ({ path: endpoint }) => {
        const socketId = ++calls.sockets;
        const socket = new EventEmitter();
        socket.fixtureId = socketId;
        socket.fixtureClosed = false;
        socket.fixtureDestroyed = false;
        let closed = false;
        socket.setEncoding = () => {};
        socket.end = () => { calls.ends++; socket.fixtureClosed = true; if (!closed) { closed = true; setImmediate(() => socket.emit("close")); } };
        socket.destroy = () => {
          calls.destroys++; socket.fixtureDestroyed = true; socket.fixtureClosed = true;
          if (!closed) { closed = true; socket.emit("close"); }
          if (options.destroyError) throw new Error("Synthetic own socket destroy failure");
        };
        socket.write = line => {
          const message = JSON.parse(line);
          calls.rpc.push({ method: message.method, params: message.params, socket: socketId });
          if (message.id === undefined) return;
          if (message.method === options.transportErrorMethod) {
            setImmediate(() => socket.emit("error", Object.assign(new Error("Synthetic transport failure"), { code: options.transportErrorCode ?? "ENOENT" })));
            return;
          }
          let error = null, result = {};
          if (options.busy && activeRpc && activeRpc !== socket && message.method !== "initialize") {
            error = { code: -32001, message: "Shared Codex broker is busy." };
          } else if (message.method === options.rpcErrorMethod) {
            error = { code: -32000, message: "Synthetic " + message.method + " failed" };
          } else if (message.method === "account/read") {
            result = AUTH[options.account ?? "chatgpt"];
          } else if (message.method === "config/read") {
            result = { config: { model_provider: "synthetic", model_providers: { synthetic: { name: "Synthetic Provider" } } } };
          }
          if (!error && message.method !== "initialize") activeRpc = socket;
          if (!error && message.method === options.silentMethod) {
            pendingFake.push({ socket, message, release: () => {
              if (activeRpc === socket) activeRpc = null;
              socket.emit("data", JSON.stringify({ id: message.id, result }) + "\n");
            } });
            return;
          }
          setTimeout(() => {
            if (activeRpc === socket) activeRpc = null;
            socket.emit("data", JSON.stringify({ id: message.id, ...(error ? { error } : { result }) }) + "\n");
          }, options.delayByMethod?.[message.method] ?? options.delay ?? 0);
        };
        setImmediate(() => ready.has(endpoint)
          ? socket.emit("connect")
          : socket.emit("error", Object.assign(new Error("Synthetic unavailable endpoint"), { code: "ECONNREFUSED" })));
        return socket;
      }
    }
  });
  // Execute actual lifecycle, client/base/facade and caller/helper bodies. Only
  // imports/exports/import.meta resolution and transport/process boundaries vary.
  let lifecycle = read("lib/broker-lifecycle.mjs").replace(/^import .*;\n/gm, "").replace(/^export /gm, "");
  lifecycle = lifecycle.replaceAll("import.meta.url", JSON.stringify(pathToFileURL(path.join(root, "release/scripts/lib/broker-lifecycle.mjs")).href));
  const app = read("lib/app-server.mjs").slice(read("lib/app-server.mjs").indexOf("function buildJsonRpcError")).replace(/^export /gm, "");
  const codex = read("lib/codex.mjs");
  const auth = codex.slice(codex.indexOf("const BUILTIN_PROVIDER_LABELS"), codex.indexOf("\nexport async function interruptAppServerTurn")).replace(/^export /gm, "");
  const companion = read("codex-companion.mjs");
  const report = companion.slice(companion.indexOf("async function buildSetupReport("), companion.indexOf("\nasync function handleSetup("));
  vm.runInContext(lifecycle + "\n" + app + "\n" + auth + "\n" + report +
    ";const realConnect=CodexAppServerClient.connect;" +
    "CodexAppServerClient.connect=async(...args)=>{const client=await realConnect(...args);recordClient(client);return client;};" +
    "globalThis.probe=getCodexAuthStatus;globalThis.report=buildSetupReport;globalThis.connect=CodexAppServerClient.connect;", Object.assign(context, { recordClient: client => clients.push(client) }));
  function existing({ legacy = false, mismatch = false, unavailable = false } = {}) {
    fs.mkdirSync(stateDir, { recursive: true });
    const endpoint = path.join(root, "existing.sock");
    const record = { endpoint, pid: 123, ...(legacy ? {} : { scriptPath: mismatch ? "/synthetic/other/broker.mjs" : scriptPath }) };
    fs.writeFileSync(stateFile, JSON.stringify(record));
    if (!unavailable) ready.add(endpoint);
    return record;
  }
  return { calls, stateFile, existing, processEnv, clients, timers, pendingFake,
    probe: opts => context.probe(root, opts), report: () => context.report(root),
    connect: opts => context.connect(root, opts) };
}
function bounded(h, maxAccount = 1) {
  assert.equal(h.calls.direct, 0);
  assert(h.calls.rpc.filter(c => c.method === "account/read").length <= maxAccount);
  assert(h.calls.rpc.every(c => ["initialize", "initialized", "account/read", "config/read"].includes(c.method)));
}
function unknown(status) {
  assert.equal(status.loggedIn, null);
  assert.equal(status.verified, null);
  assert.equal(status.requiresOpenaiAuth, null);
  assert.match(status.detail, /unverified|could not be verified/i);
}
for (const kind of ["chatgpt", "apiKey", "noAuth"]) {
  test("fresh workspace obtains actual " + kind + " fixture status through one lifecycle start", async t => {
    const h = harness(t, { account: kind });
    const status = await h.probe();
    assert.equal(status.loggedIn, true);
    assert.equal(status.source, "app-server");
    assert.equal(status.authMethod, kind === "noAuth" ? null : kind);
    assert.equal(status.requiresOpenaiAuth, kind !== "noAuth");
    assert.equal(h.calls.starts.length, 1);
    assert.equal(h.calls.rpc.filter(c => c.method === "account/read").length, 1);
    assert.equal(h.calls.rpc.filter(c => c.method === "config/read").length, 1);
    assert.deepEqual(h.calls.rpc.find(c => c.method === "account/read").params, { refreshToken: false });
    assert.equal(JSON.parse(fs.readFileSync(h.stateFile)).pid, 4001);
    bounded(h);
  });
}
test("fresh workspace preserves a positively reported logged-out state", async t => {
  const h = harness(t, { account: "loggedOut" });
  const status = await h.probe();
  assert.equal(status.loggedIn, false);
  assert.equal(status.requiresOpenaiAuth, true);
  assert.equal(h.calls.starts.length, 1);
  bounded(h);
});
test("verified existing broker is reused without expansion", async t => {
  const h = harness(t); h.existing();
  assert.equal((await h.probe()).loggedIn, true);
  assert.equal(h.calls.starts.length, 0); bounded(h);
});
for (const mode of ["legacy", "mismatch", "unavailable"]) {
  test(mode + " state remains held and auth remains unknown", async t => {
    const h = harness(t); h.existing({ [mode]: true });
    const before = fs.readFileSync(h.stateFile);
    unknown(await h.probe());
    assert.equal(h.calls.starts.length, 0);
    assert.deepEqual(fs.readFileSync(h.stateFile), before);
    bounded(h, 0);
  });
}
test("corrupt state is preserved without replacement or false logout", async t => {
  const h = harness(t); h.existing(); fs.writeFileSync(h.stateFile, "{invalid");
  unknown(await h.probe());
  assert.equal(fs.readFileSync(h.stateFile, "utf8"), "{invalid");
  assert.equal(h.calls.starts.length, 0); bounded(h, 0);
});
for (const route of ["options-env", "ambient-env"]) {
  test("verified explicit endpoint route " + route + " performs no startup", async t => {
    const h = harness(t);
    const record = h.existing();
    const options = route === "options-env" ? { env: { [ENDPOINT_ENV]: record.endpoint } } : {};
    if (route === "ambient-env") h.processEnv[ENDPOINT_ENV] = record.endpoint;
    assert.equal((await h.probe(options)).loggedIn, true);
    assert.equal(h.calls.starts.length, 0); bounded(h);
  });
}

test("unknown explicit endpoint never becomes an authorized fresh start", async t => {
  const h = harness(t);
  unknown(await h.probe({ env: { [ENDPOINT_ENV]: "/synthetic/unknown.sock" } }));
  assert.equal(h.calls.starts.length, 0); bounded(h, 0);
});
for (const method of ["account/read", "config/read", "initialize"]) {
  test("RPC error at " + method + " is unknown and never replayed", async t => {
    const h = harness(t, { rpcErrorMethod: method }); h.existing();
    unknown(await h.probe());
    assert.equal(h.calls.starts.length, 0); bounded(h);
    assert.equal(h.calls.rpc.filter(c => c.method === method).length, 1);
  });
}
for (const code of ["ENOENT", "ECONNREFUSED"]) {
  test("transport " + code + " after entering auth read has no retry", async t => {
    const h = harness(t, { transportErrorMethod: "account/read", transportErrorCode: code }); h.existing();
    unknown(await h.probe());
    assert.equal(h.calls.starts.length, 0);
    assert.equal(h.calls.rpc.filter(c => c.method === "account/read").length, 1); bounded(h);
  });
}
test("uncertain startup identity remains recorded across a later probe", async t => {
  const h = harness(t, { spawnError: "ENOENT" });
  unknown(await h.probe());
  const before = fs.readFileSync(h.stateFile);
  unknown(await h.probe());
  assert.equal(h.calls.starts.length, 1);
  assert.deepEqual(fs.readFileSync(h.stateFile), before); bounded(h, 0);
});
test("parallel probes serialize startup; busy replies remain unknown without direct fallback", async t => {
  const h = harness(t, { busy: true, delay: 3 });
  const results = await Promise.all(Array.from({ length: 8 }, () => h.probe()));
  assert.equal(h.calls.starts.length, 1);
  assert(results.some(s => s.loggedIn === true));
  for (const status of results) if (status.loggedIn !== true) unknown(status);
  bounded(h, 8);
  assert(h.calls.rpc.filter(c => c.method === "account/read").length <= 8);
  for (const id of new Set(h.calls.rpc.map(c => c.socket))) {
    for (const method of ["account/read", "config/read"]) {
      assert(h.calls.rpc.filter(c => c.socket === id && c.method === method).length <= 1);
    }
  }
});
test("missing CLI is not a claim about account login", async t => {
  const h = harness(t, { binaryMissing: true });
  const status = await h.probe();
  assert.equal(status.available, false);
  assert.equal(status.loggedIn, null);
  assert.equal(h.calls.starts.length, 0); bounded(h, 0);
});
test("setup readiness stays boolean false while auth is unknown", async t => {
  const h = harness(t); h.existing({ legacy: true });
  const result = await h.report();
  assert.equal(result.ready, false);
  unknown(result.auth);
  assert(!result.nextSteps.some(s => /codex login/.test(s))); bounded(h, 0);
});

for (const account of ["chatgpt", "apiKey", "noAuth", "loggedOut"]) {
  test("setup consumer preserves known " + account + " status", async t => {
    const h = harness(t, { account });
    const result = await h.report();
    assert.equal(result.ready, account !== "loggedOut");
    assert.equal(result.auth.loggedIn, account !== "loggedOut");
    assert.equal(result.nextSteps.some(s => /codex login/.test(s)), account === "loggedOut");
    assert.equal(h.calls.starts.length, 1); bounded(h);
  });
}
for (const method of ["account/read", "config/read"]) {
  test("setup consumer never prescribes login after failed " + method, async t => {
    const h = harness(t, { rpcErrorMethod: method }); h.existing();
    const result = await h.report();
    assert.equal(result.ready, false); unknown(result.auth);
    assert(!result.nextSteps.some(s => /codex login/.test(s))); bounded(h);
  });
}
for (const ambient of [false, true]) {
  test("mismatched explicit endpoint stays unknown without expansion: ambient=" + ambient, async t => {
    const h = harness(t); h.existing();
    const env = { [ENDPOINT_ENV]: "/synthetic/wrong.sock" };
    if (ambient) Object.assign(h.processEnv, env);
    const before = fs.readFileSync(h.stateFile);
    unknown(await h.probe(ambient ? {} : { env }));
    assert.deepEqual(fs.readFileSync(h.stateFile), before);
    assert.equal(h.calls.starts.length, 0); bounded(h, 0);
  });
}

async function settled(operation, guardMs = 250) {
  let guard;
  try {
    return await Promise.race([
      operation.then(value => ({ settled: true, value })),
      new Promise(resolve => { guard = setTimeout(() => resolve({ settled: false }), guardMs); })
    ]);
  } finally { clearTimeout(guard); }
}
function clearedTimers(h) {
  assert(h.timers.every(timer => timer.cleared), JSON.stringify(h.timers.map(({ ms, cleared, fired }) => ({ ms, cleared, fired }))));
}
for (const method of ["account/read", "config/read"]) {
  test("silent " + method + " times out once and discards its late reply", repeated(async t => {
    const h = harness(t, { silentMethod: method }); h.existing();
    const result = await settled(h.probe({ authStatusTimeoutMs: 20 }));
    assert.equal(result.settled, true, "status probe must settle before fixture guard");
    unknown(result.value);
    assert.match(result.value.detail, /deadline|timed out/i);
    assert.equal(h.calls.destroys, 1);
    assert.equal(h.clients[0].pending.size, 0);
    assert.equal(h.clients[0].exitResolved, true);
    assert.equal(h.calls.rpc.filter(c => c.method === method).length, 1);
    if (method === "account/read") assert.equal(h.calls.rpc.filter(c => c.method === "config/read").length, 0);
    clearedTimers(h);
    const before = h.calls.rpc.length;
    for (const item of h.pendingFake) item.release();
    await new Promise(resolve => setTimeout(resolve, 35));
    assert.equal(h.calls.rpc.length, before);
    bounded(h);
  }));
}
test("one status deadline covers the complete account/config chain", repeated(async t => {
  const h = harness(t, { delayByMethod: { "account/read": 15, "config/read": 35 } }); h.existing();
  const result = await settled(h.probe({ authStatusTimeoutMs: 40 }));
  assert.equal(result.settled, true); unknown(result.value);
  assert.equal(h.calls.rpc.filter(c => c.method === "config/read").length, 1);
  assert.equal(h.timers.filter(timer => timer.ms === 40).length, 1);
  assert.equal(h.calls.destroys, 1); clearedTimers(h); bounded(h);
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.equal(h.clients[0].pending.size, 0);
}));
for (const mode of ["success", "account-error", "config-error", "transport-error"]) {
  test("status deadline is cleared on " + mode, repeated(async t => {
    const h = harness(t, {
      rpcErrorMethod: mode === "account-error" ? "account/read" : mode === "config-error" ? "config/read" : undefined,
      transportErrorMethod: mode === "transport-error" ? "account/read" : undefined
    }); h.existing();
    const result = await settled(h.probe({ authStatusTimeoutMs: 60 }));
    assert.equal(result.settled, true);
    if (mode === "success") assert.equal(result.value.loggedIn, true); else unknown(result.value);
    const budgetTimers = h.timers.filter(timer => timer.ms === 60);
    assert.equal(budgetTimers.length, 1);
    assert.equal(budgetTimers[0].cleared, true);
    assert.equal(budgetTimers[0].fired, false);
    clearedTimers(h); bounded(h);
    const destroyed = h.calls.destroys;
    await new Promise(resolve => setTimeout(resolve, 75));
    assert.equal(h.calls.destroys, destroyed);
  }));
}
for (const budget of [-1, Infinity, NaN, "20"]) {
  test("invalid auth budget fails unknown before connect: " + String(budget), repeated(async t => {
    const h = harness(t);
    const result = await settled(h.probe({ authStatusTimeoutMs: budget }));
    assert.equal(result.settled, true); unknown(result.value);
    assert.match(result.value.detail, /finite|non-negative/i);
    assert.equal(h.calls.starts.length, 0);
    assert.equal(h.calls.sockets, 0);
    assert.equal(h.timers.length, 0); bounded(h, 0);
  }));
}
test("zero auth budget expires without RPC replay or replacement", repeated(async t => {
  const h = harness(t, { silentMethod: "account/read" }); h.existing();
  const result = await settled(h.probe({ authStatusTimeoutMs: 0 }));
  assert.equal(result.settled, true); unknown(result.value);
  assert.equal(h.calls.destroys, 1);
  assert.equal(h.calls.starts.length, 0);
  clearedTimers(h); bounded(h);
}));
test("a failed own-socket abort still settles status and preserves timeout diagnosis", repeated(async t => {
  const h = harness(t, { silentMethod: "account/read", destroyError: true }); h.existing();
  const result = await settled(h.probe({ authStatusTimeoutMs: 20 }));
  assert.equal(result.settled, true); unknown(result.value);
  assert.match(result.value.detail, /deadline|timed out/i);
  assert.match(result.value.detail, /cleanup|abort/i);
  assert.equal(h.clients[0].exitResolved, true);
  assert.equal(h.clients[0].pending.size, 0);
  assert.equal(h.calls.destroys, 1); clearedTimers(h); bounded(h);
}));
test("timeout destroys only this probe while another connected client stays usable", repeated(async t => {
  const h = harness(t, { silentMethod: "account/read" });
  const record = h.existing();
  const foreign = await h.connect({ brokerEndpoint: record.endpoint });
  const result = await settled(h.probe({ env: { [ENDPOINT_ENV]: record.endpoint }, authStatusTimeoutMs: 20 }));
  assert.equal(result.settled, true); unknown(result.value);
  assert.equal(foreign.socket.fixtureDestroyed, false);
  assert.equal(foreign.socket.fixtureClosed, false);
  assert.equal(foreign.exitResolved, undefined);
  const config = await foreign.request("config/read", { includeLayers: false });
  assert.equal(config.config.model_provider, "synthetic");
  await foreign.close();
  assert.equal(h.calls.destroys, 1); clearedTimers(h); bounded(h);
}));
test("busy status probe leaves a foreign active request and result intact", repeated(async t => {
  const h = harness(t, { silentMethod: "config/read", busy: true });
  const record = h.existing();
  const foreign = await h.connect({ brokerEndpoint: record.endpoint });
  const foreignWork = foreign.request("config/read", { includeLayers: false });
  foreignWork.catch(() => {});  // an attempt that fails before the await below must not end the whole run
  assert.equal(foreign.pending.size, 1);
  const result = await settled(h.probe({ env: { [ENDPOINT_ENV]: record.endpoint }, authStatusTimeoutMs: 20 }));
  assert.equal(result.settled, true); unknown(result.value);
  assert.equal(foreign.pending.size, 1);
  assert.equal(foreign.socket.fixtureDestroyed, false);
  assert.equal(foreign.socket.fixtureClosed, false);
  assert.equal(h.calls.destroys, 0);
  h.pendingFake.find(item => item.socket === foreign.socket).release();
  assert.equal((await foreignWork).config.model_provider, "synthetic");
  await foreign.close();
  clearedTimers(h); bounded(h);
}));
for (const method of ["account/read", "config/read"]) {
  test("setup consumer bounds silent " + method + " using default status budget", repeated(async t => {
    const h = harness(t, { silentMethod: method }); h.existing();
    const result = await settled(h.report(), 6500);
    assert.equal(result.settled, true);
    assert.equal(result.value.ready, false);
    unknown(result.value.auth);
    assert.match(result.value.auth.detail, /deadline|timed out/i);
    assert(!result.value.nextSteps.some(step => /codex login/.test(step)));
    assert.equal(h.timers.filter(timer => timer.ms === 5000).length, 2, "initialize and one status-chain deadline");
    clearedTimers(h); bounded(h);
  }, 5));
}
