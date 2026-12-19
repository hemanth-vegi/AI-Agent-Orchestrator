import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { test } from "node:test";
import { isProcessAlive, terminateChildProcessTree } from "../src/processControl";

test("process liveness probe distinguishes live, missing, and inaccessible PIDs", () => {
  assert.equal(isProcessAlive(42, () => true), true);
  assert.equal(isProcessAlive(42, () => {
    throw Object.assign(new Error("not found"), { code: "ESRCH" });
  }), false);
  assert.equal(isProcessAlive(42, () => {
    throw Object.assign(new Error("access denied"), { code: "EPERM" });
  }), true);
  assert.equal(isProcessAlive(0, () => true), false);
});

test("Windows stop requests termination of the Orchestrator process tree", () => {
  const calls: unknown[][] = [];
  const killer = new EventEmitter();
  let parentKilled = false;
  const result = terminateChildProcessTree({
    pid: 4321,
    exitCode: null,
    kill: () => {
      parentKilled = true;
      return true;
    },
  }, "win32", ((...args: unknown[]) => {
    calls.push(args);
    return killer as never;
  }) as never);

  assert.equal(result, true);
  assert.equal(calls.length, 1);
  assert.match(String(calls[0][0]), /taskkill\.exe$/i);
  assert.deepEqual(calls[0][1], ["/PID", "4321", "/T", "/F"]);
  killer.emit("close", 0);
  assert.equal(parentKilled, false);
});

test("failed Windows tree termination falls back to the child process handle", () => {
  let parentKilled = false;
  const killer = new EventEmitter();
  terminateChildProcessTree({
    pid: 4321,
    exitCode: null,
    kill: () => {
      parentKilled = true;
      return true;
    },
  }, "win32", (() => killer as never) as never);

  killer.emit("close", 1);
  assert.equal(parentKilled, true);
});
