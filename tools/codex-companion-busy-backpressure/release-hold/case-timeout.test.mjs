import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { CASE_TIMEOUT_MS, withCaseTimeout } from "./with-case-timeout.mjs";

const helper = pathToFileURL(path.join(import.meta.dirname, "with-case-timeout.mjs")).href;
function runCases(t, source) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "companion-case-deadline-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const name of ["home", "codex", "tmp"]) fs.mkdirSync(path.join(dir, name));
  const file = path.join(dir, "cases.test.mjs");
  fs.writeFileSync(file, `import test from ${JSON.stringify(helper)};\n${source}`);
  const env = { PATH: process.env.PATH, HOME: path.join(dir, "home"),
    CODEX_HOME: path.join(dir, "codex"), TMPDIR: path.join(dir, "tmp") };
  // This child creates no workers, sockets or detached descendants; spawnSync
  // reaps it. The admitted external supervisor still bounds this whole test job.
  return spawnSync(process.execPath, ["--test", "--test-reporter=tap", "--test-concurrency=1", file],
    { cwd: dir, env, encoding: "utf8", timeout: 60000 });
}

test("default case deadline stays30s and cannot weaken an explicit stricter deadline", () => {
  const calls = [], fn = () => {};
  const register = withCaseTimeout((...args) => { calls.push(args); return "registered"; });
  assert.equal(CASE_TIMEOUT_MS, 30000);
  assert.equal(register("default", fn), "registered");
  register("stricter", { timeout: 40, concurrency: false }, fn);
  register("larger", { timeout: 60000 }, fn);
  register("infinite", { timeout: Infinity }, fn);
  assert.deepEqual(calls.map(call => call[1].timeout), [30000, 40, 30000, 30000]);
  assert.equal(calls[1][1].concurrency, false);
  assert(calls.every(call => call[2] === fn));
});

test("sequential cases may exceed a case budget in aggregate without a file cancellation", t => {
  // A busy host may cancel a healthy case, so the same check gets 20 attempts; a budget shared by the
  // cases fails every one of them. A hung child is not repeated, and no attempt starts after 100 s: the
  // package test stops this file at 300 s.
  let result;
  const last = Date.now() + 100000;
  for (let attempt = 0; attempt < 20 && Date.now() < last; attempt++) {
    result = runCases(t, `
      for (let n=0;n<3;n++) test('bounded case '+n,{timeout:250},
        () => new Promise(resolve => setTimeout(resolve,100)));
    `);
    if (result.error || result.status === 0) break;
  }
  assert.equal(result.error, undefined);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /# pass 3/);
  assert.match(result.stdout, /# cancelled 0/);
  const durations = [...result.stdout.matchAll(/duration_ms: ([\d.]+)/g)].map(match => Number(match[1]));
  assert(durations.slice(0,3).reduce((a,b)=>a+b,0)>250, result.stdout);
});

test("one silent case still fails on its own deadline and its child is reaped", t => {
  const result = runCases(t, `
    test('silent case',{timeout:50}, async t => {
      const keepAlive=setInterval(()=>{},1000);
      t.after(()=>clearInterval(keepAlive));
      await new Promise(()=>{});
    });
  `);
  assert.equal(result.error, undefined);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  assert.match(result.stdout, /failureType: 'testTimeoutFailure'/);
  assert.match(result.stdout, /test timed out after 50ms/);
});
