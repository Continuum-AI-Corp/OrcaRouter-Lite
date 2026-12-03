// Unit tests for the engine client's identity gate. Run: npm test (node --test)
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { createEngine, panelEngine } from "../ui/api.js";

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function fakeWindow(invoke) {
  return {
    location: { origin: "http://127.0.0.1:4141", hash: "" },
    __ORCA__: { key: "orca-app-key" },
    __TAURI__: invoke ? { core: { invoke } } : undefined,
  };
}

function recordFetches(log) {
  globalThis.fetch = async (url, init) => {
    log.push(`fetch ${url} ${init.headers.Authorization}`);
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  };
}

test("the app checks the engine before every request that carries the key", async () => {
  const log = [];
  recordFetches(log);
  const engine = createEngine(fakeWindow(async (cmd) => log.push(cmd)));
  await engine.summary();
  await panelEngine(engine).local();
  assert.deepEqual(log, [
    "verify_engine",
    `fetch http://127.0.0.1:4141/v1/app/summary?tz_offset_minutes=${-new Date().getTimezoneOffset()} Bearer orca-app-key`,
    "verify_engine",
    "fetch http://127.0.0.1:4141/v1/app/local Bearer orca-app-key",
  ]);
});

test("the key is not sent when the engine fails the check", async () => {
  const log = [];
  recordFetches(log);
  const engine = createEngine(fakeWindow(async () => {
    throw new Error("Another program is using port 4141");
  }));
  await assert.rejects(engine.agents(), { status: 0 });
  await assert.rejects(panelEngine(engine).local(), { status: 0 });
  assert.deepEqual(log, []);
});

test("concurrent requests share one check, and the next request checks again", async () => {
  const log = [];
  recordFetches(log);
  let checks = 0;
  const engine = createEngine(fakeWindow(async () => {
    checks += 1;
  }));
  await Promise.all([engine.summary(), engine.agents(), engine.settings()]);
  assert.equal(checks, 1);
  await engine.agents();
  assert.equal(checks, 2);
  assert.equal(log.length, 4);
});

test("in a plain browser there is no bridge, and requests go straight out", async () => {
  const log = [];
  recordFetches(log);
  await createEngine(fakeWindow(null)).agents();
  assert.deepEqual(log, ["fetch http://127.0.0.1:4141/v1/app/agents Bearer orca-app-key"]);
});
