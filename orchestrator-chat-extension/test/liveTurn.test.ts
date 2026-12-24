import assert from "node:assert/strict";
import { test } from "node:test";
import type { ActivityStep, TokenUsageEvent } from "../src/chatBackend";
import {
  addFailoverStep,
  attachDraft,
  addProviderErrorStep,
  closeSteps,
  describeAgentStep,
  describeTarget,
  mergeActivityStep,
  routeLabel,
  shortModelName,
  STARTING_STEP_ID,
  stripToolMarkup,
  TokenMeter,
} from "../src/liveTurn";

function usage(phase: TokenUsageEvent["phase"], input: number, output: number, estimated = phase !== "final"): TokenUsageEvent {
  return {
    agent: "cline-groq", provider: "groq", model: "gpt-oss-120b",
    promptTokens: input, completionTokens: output, totalTokens: input + output, phase, estimated,
  };
}

function step(id: string, kind: ActivityStep["kind"], label: string, status: ActivityStep["status"]): ActivityStep {
  return { id, kind, label, status };
}

test("TokenMeter replaces live estimates and adds only final counts", () => {
  const meter = new TokenMeter();
  meter.startTurn();
  meter.record(usage("preflight", 1000, 0));
  meter.record(usage("streaming", 1000, 50));
  meter.record(usage("streaming", 1000, 90));
  assert.deepEqual(meter.snapshot().turn, { input: 1000, output: 90, total: 1090, estimated: true });

  meter.record(usage("final", 1400, 410));
  assert.deepEqual(meter.snapshot().turn, { input: 1400, output: 410, total: 1810, estimated: false });

  meter.startTurn();
  assert.equal(meter.snapshot().turn.total, 0);
  meter.record(usage("final", 100, 10));
  assert.equal(meter.snapshot().turn.total, 110);
  assert.deepEqual(meter.snapshot().session, { input: 1500, output: 420, total: 1920, estimated: false });

  const reloaded = new TokenMeter();
  reloaded.load(meter.snapshot());
  assert.deepEqual(reloaded.snapshot(), meter.snapshot());
});

test("TokenMeter keeps the estimate of a request that never reported a final count", () => {
  const meter = new TokenMeter();
  meter.startTurn();
  meter.record(usage("streaming", 500, 20));
  meter.record(usage("preflight", 600, 0));
  meter.record(usage("final", 610, 40));
  const { turn } = meter.snapshot();
  assert.equal(turn.total, 520 + 650);
  assert.equal(turn.estimated, true);
});

test("agent steps become short rows, and a failover shows once", () => {
  assert.deepEqual(
    describeAgentStep({ kind: "route", label: "Routing", detail: "openrouter/nvidia/nemotron:free", status: "running" }),
    { kind: "route", label: "Routed to OpenRouter", detail: "nvidia/nemotron:free", status: "done" },
  );
  assert.equal(
    describeAgentStep({ kind: "read", label: "Read", detail: "src/hello_test.py", status: "done" }).label,
    "Read hello_test.py",
  );

  let steps = mergeActivityStep([], step(STARTING_STEP_ID, "progress", "Starting the agent", "running"));
  steps = mergeActivityStep(steps, step("a", "route", "Routed to OpenRouter", "done"));
  assert.deepEqual(steps.map((item) => item.id), ["a"]);

  const event = {
    fromAgent: "a", fromProvider: "openrouter", fromModel: "m1",
    toAgent: "b", toProvider: "groq", toModel: "m2", toLabel: "Groq", statusCode: 429, reason: "Rate limit",
  };
  steps = addProviderErrorStep(steps, {
    agent: "a", provider: "openrouter", model: "m1", statusCode: 429, category: "rate_limit", reason: "Rate limit",
  });
  steps = addFailoverStep(steps, event);
  steps = mergeActivityStep(steps, step("f", "failover", "Switched to groq/m2", "warning"));
  assert.deepEqual(steps.map((item) => [item.label, item.status]), [
    ["Routed to OpenRouter", "done"],
    ["OpenRouter 429 → Groq", "warning"],
  ]);

  // A staged file has its own row, so the edit step that produced it does not repeat it.
  const edited = mergeActivityStep(
    mergeActivityStep(
      mergeActivityStep([], step("e", "edit", "Applying file changes", "running")),
      { ...step("s", "edit", "Edited hello.py", "done"), path: "C:\\p\\hello.py" },
    ),
    { ...step("e", "edit", "Edited hello.py", "done"), detail: "hello.py" },
  );
  assert.deepEqual(edited.map((item) => item.id), ["s"]);

  steps = mergeActivityStep(steps, step("t", "thinking", "Thinking", "running"));
  assert.equal(closeSteps(steps, "error")[2].status, "error");
});

test("describeTarget turns the bracketed summaries into short rows", () => {
  assert.deepEqual(
    describeTarget("[TARGET RESOLUTION] Source: CURRENT_WORKSPACE\n[TARGET WORKSPACE]: C:\\code\\demo"),
    { label: "Working in demo", detail: "C:\\code\\demo", status: "done" },
  );
  assert.equal(
    describeTarget("[TARGET RESOLUTION] Source: X\n[TARGET DESTINATION]: C:\\code\\a.py\n[WORKING DIRECTORY]: C:\\code")?.label,
    "Target: a.py",
  );
  assert.equal(describeTarget("[TARGET DESTINATION]: Chat Output Only (Read-Only Q&A / Explanation)")?.label, "Answering in chat");
  assert.equal(describeTarget("[FILE MODIFIED AND READ BACK]: C:\\code\\a.py (12 bytes; SHA-256 ab)")?.label, "Verified a.py");
  assert.equal(describeTarget("[FILE NOT VERIFIED]: C:\\code\\a.py — unchanged")?.status, "warning");
  assert.equal(describeTarget("[WORKSPACE PATH]: C:\\code (No specific file was verified)"), undefined);
});

test("routeLabel names the provider once", () => {
  assert.equal(routeLabel("openrouter", "openrouter/free"), "openrouter/free");
  assert.equal(routeLabel("openrouter", "openrouter/openrouter/free"), "openrouter/free");
  assert.equal(routeLabel("openrouter", "nvidia/x:free"), "openrouter/nvidia/x:free");
  assert.equal(routeLabel("ollama", "vega:latest"), "ollama/vega:latest");
  assert.equal(routeLabel("", "vega:latest"), "vega:latest");
});

test("stripToolMarkup removes raw tool-call tags and keeps quoted code", () => {
  assert.equal(stripToolMarkup("I'll start.<tool_call>\n\n</arg_value></tool_call>"), "I'll start.");
  assert.equal(stripToolMarkup("A<tool_call>\n<function=read>\n</function>"), "A");
  assert.equal(stripToolMarkup("A</arg_value> B"), "A B");
  assert.equal(stripToolMarkup("Lost.<tool_call>read\n\nNext part."), "Lost.\n\nNext part.");
  const quoted = "Remove `<tool_call>` here:\n```xml\n<tool_call>x</tool_call>\n```\nif a < b";
  assert.equal(stripToolMarkup(quoted), quoted);
});

test("a draft goes under the step that wrote it, and openrouter/free keeps its full name", () => {
  const steps = [step("a", "thinking", "Reading the request", "error"), step("b", "failover", "A -> B", "warning")];
  assert.equal(attachDraft(steps, "half an answer")[0].outputPreview, "half an answer");
  assert.equal(attachDraft(steps, "  "), steps);
  assert.equal(shortModelName("openrouter", "free"), "openrouter/free");
  assert.equal(shortModelName("groq", "openai/gpt-oss-120b"), "openai/gpt-oss-120b");
});
