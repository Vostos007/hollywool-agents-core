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
function harness(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "companion-auth-probe-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const stateDir = path.join(root, "state");
  const stateFile = path.join(stateDir, "broker.json");
  const scriptPath = path.join(root, "release/scripts/app-server-broker.mjs");
  const ready = new Set();
  const calls = { starts: [], direct: 0, rpc: [], ends: 0, destroys: 0, sockets: 0 };
  let activeRpc = null;
  const processEnv = { ...(options.ambientEnv ?? {}) };
  const context = vm.createContext({
    fs, path, URL, fileURLToPath, performance, setTimeout, clearTimeout,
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
        let closed = false;
        socket.setEncoding = () => {};
        socket.end = () => { calls.ends++; if (!closed) { closed = true; setImmediate(() => socket.emit("close")); } };
        socket.destroy = () => { calls.destroys++; if (!closed) { closed = true; socket.emit("close"); } };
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
          setTimeout(() => {
            if (activeRpc === socket) activeRpc = null;
            socket.emit("data", JSON.stringify({ id: message.id, ...(error ? { error } : { result }) }) + "\n");
          }, options.delay ?? 0);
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
    ";globalThis.probe=getCodexAuthStatus;globalThis.report=buildSetupReport;", context);
  function existing({ legacy = false, mismatch = false, unavailable = false } = {}) {
    fs.mkdirSync(stateDir, { recursive: true });
    const endpoint = path.join(root, "existing.sock");
    const record = { endpoint, pid: 123, ...(legacy ? {} : { scriptPath: mismatch ? "/synthetic/other/broker.mjs" : scriptPath }) };
    fs.writeFileSync(stateFile, JSON.stringify(record));
    if (!unavailable) ready.add(endpoint);
    return record;
  }
  return { calls, stateFile, existing, processEnv, probe: opts => context.probe(root, opts), report: () => context.report(root) };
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
