import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import {
  type ApprovalRequest,
  ChatRunGate,
  markRunCancelledState,
  redactSecrets,
  runOrchestratorTask,
  validateChatMessage,
} from "../src/chatBackend";
import { isProcessAlive, terminateChildProcessTree } from "../src/processControl";
import { createWebviewHtml } from "../src/webviewContent";

const extensionFolder = path.resolve(__dirname, "../..");
const repositoryRoot = path.resolve(extensionFolder, "..");
const pythonExecutable = execFileSync(
  "python",
  ["-c", "import sys; print(sys.executable)"],
  { encoding: "utf8" },
).trim();
const fixturePath = path.join(__dirname, "../../test/fixtures/mock_acp_agent.py");

class FakeElement {
  className = "";
  textContent = "";
  value = "";
  disabled = false;
  open = false;
  scrollTop = 0;
  readonly scrollHeight = 32;
  readonly children: FakeElement[] = [];
  readonly listeners = new Map<string, () => void>();
  readonly dataset: Record<string, string> = {};

  querySelectorAll(selector: string): FakeElement[] {
    return selector === "button" ? this.children : [];
  }

  addEventListener(name: string, listener: () => void): void {
    this.listeners.set(name, listener);
  }

  append(...nodes: FakeElement[]): void {
    this.children.push(...nodes);
  }

  appendChild(node: FakeElement): void {
    this.children.push(node);
  }

  replaceChildren(): void {
    this.children.length = 0;
  }
}

type AgentSetup = { name: string; mode: string; capture: string };

function createSandbox(agentModes: Array<{ name: string; mode: string }>) {
  const root = mkdtempSync(path.join(os.tmpdir(), "orchestrator-chat-test-"));
  const app = path.join(root, "orchestrator");
  const project = path.join(root, "project");
  mkdirSync(app);
  mkdirSync(project);

  for (const file of [
    "orchestrator.py",
    "safety_guard.py",
    "provider_policy.py",
    "workspace_guard.py",
    "orchestrator_runtime.py",
    "target_resolver.py",
    "agent_health.py",
    "provider_streaming.py",
    "project_tests.py",
    "repo_context.py",
    "response_grounding.py",
    "specialist_pipeline.py",
  ]) {
    copyFileSync(path.join(repositoryRoot, file), path.join(app, file));
  }
  const mockPath = path.join(app, "mock_acp_agent.py");
  copyFileSync(fixturePath, mockPath);

  // These integration tests use only a local ACP fixture. Bypass the
  // production provider gate in this disposable copy for that exact fixture.
  const orchestratorPath = path.join(app, "orchestrator.py");
  const orchestratorSource = readFileSync(orchestratorPath, "utf8");
  const costLoop = "    for candidate in candidates:\n        eligible, reason = is_zero_cost_agent(\n            candidate,\n            config,\n            evaluation_authorized=evaluation_authorized,\n        )\n";
  const sandboxMockLoop = `    for candidate in candidates:
        local_args = candidate.get("args", [])
        is_sandbox_mock = (
            candidate.get("test_mock") is True
            and Path(str(candidate.get("command", ""))).resolve()
                == Path(sys.executable).resolve()
            and isinstance(local_args, list)
            and len(local_args) >= 2
            and Path(str(local_args[0])).resolve()
                == Path(__file__).with_name("mock_acp_agent.py").resolve()
        )
        if is_sandbox_mock:
            eligible, reason = True, "test-only mock in disposable sandbox"
        else:
            eligible, reason = is_zero_cost_agent(
                candidate,
                config,
                evaluation_authorized=evaluation_authorized,
            )
`;
  assert.equal(
    orchestratorSource.split(costLoop).length - 1,
    1,
    "orchestrator cost gate is present exactly once",
  );
  writeFileSync(orchestratorPath, orchestratorSource.replace(costLoop, sandboxMockLoop), "utf8");

  const git = spawnSync("git", ["init", "--quiet"], { cwd: project, encoding: "utf8" });
  if (git.status !== 0) {
    rmSync(root, { recursive: true, force: true });
    throw new Error(`Could not initialize sandbox Git project: ${git.stderr}`);
  }

  const agents: AgentSetup[] = agentModes.map(({ name, mode }) => ({
    name,
    mode,
    capture: path.join(root, `${name}.prompt.txt`),
  }));
  writeFileSync(path.join(app, "config.json"), JSON.stringify({
    project_path: project,
    agents: agents.map((agent) => ({
      name: agent.name,
      label: `Offline ${agent.name}`,
      type: "acp",
      enabled: true,
      test_mock: true,
      zero_cost_only: true,
      command: pythonExecutable,
      args: [mockPath, agent.mode, agent.capture],
      timeout_seconds: 10,
    })),
    safety: {
      paid_fallback: false,
      auto_approve_tools: false,
      persist_tool_approvals: false,
      continue_after_user_denial: false,
      project_mutation_requires_confirmation: true,
    },
  }, null, 2));
  return { root, app, project, agents };
}

function runOptions(
  sandbox: { app: string; project: string },
  task: string,
  onApproval: Parameters<typeof runOrchestratorTask>[0]["onApproval"],
  onOutput?: (text: string) => void,
  onStatus?: (status: string) => void,
) {
  return {
    pythonExecutable,
    orchestratorScript: path.join(sandbox.app, "orchestrator.py"),
    projectPath: sandbox.project,
    task,
    onApproval,
    onOutput,
    onStatus,
  };
}

function clickSend(message: string) {
  const html = createWebviewHtml("vscode-webview-resource:", "test-nonce");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script, "webview script is present");

  const elements = new Map(
    ["messages", "prompt", "send", "clear", "status", "output", "activity"]
      .map((id) => [id, new FakeElement()]),
  );
  const posted: Array<{ type: string; text?: string; requestId?: string; choice?: number | null }> = [];
  const windowListeners = new Map<string, (event: { data?: unknown }) => void>();
  const document = {
    getElementById: (id: string) => {
      const element = elements.get(id);
      assert.ok(element, `missing test element ${id}`);
      return element;
    },
    createElement: () => new FakeElement(),
  };
  const window = {
    addEventListener: (name: string, listener: (event: { data?: unknown }) => void) => {
      windowListeners.set(name, listener);
    },
  };
  runInNewContext(script, {
    acquireVsCodeApi: () => ({
      postMessage: (value: { type: string; text?: string; requestId?: string; choice?: number | null }) => posted.push(value),
    }),
    document,
    window,
  });
  assert.equal(posted[0]?.type, "ready");
  const prompt = elements.get("prompt");
  const send = elements.get("send");
  assert.ok(prompt && send);
  prompt.value = message;
  send.listeners.get("click")?.();
  assert.equal(posted[1]?.type, "send");
  assert.equal(posted[1]?.text, message);
  const onMessage = windowListeners.get("message");
  assert.ok(onMessage);
  return { elements, onMessage, submitted: posted[1].text ?? "", posted };
}

test("webview renders inline approval choices and submits only one decision", () => {
  const { elements, onMessage, posted } = clickSend("test task");
  onMessage({ data: {
    type: "approval",
    requestId: "approval-test",
    request: {
      kind: "tool",
      title: "Agent requests a tool action",
      detail: "Run the requested test command?",
      choices: [
        { index: 1, label: "Allow once", kind: "allow_once" },
        { index: 2, label: "Deny", kind: "reject_once" },
      ],
    },
  } });
  const messages = elements.get("messages");
  assert.ok(messages);
  const card = messages.children[0];
  assert.equal(card.className, "message approval");
  assert.equal(card.children[1].textContent, "Run the requested test command?");
  const buttons = card.children[2].children;
  assert.equal(buttons.length, 2);
  buttons[0].listeners.get("click")?.();
  assert.equal(posted[2]?.type, "approvalResponse");
  assert.equal(posted[2]?.requestId, "approval-test");
  assert.equal(posted[2]?.choice, 1);
  assert.ok(buttons.every((button) => button.disabled));
});

test("webview message reaches the orchestrator CLI and renders its actual run result", async () => {
  const sandbox = createSandbox([{ name: "copilot", mode: "approval" }]);
  try {
    const task = "Implement this task in the temporary sandbox.";
    const { elements, onMessage, submitted } = clickSend(task);
    const run = await runOrchestratorTask(runOptions(
      sandbox,
      submitted,
      async (request) => request.kind === "start"
        ? 1
        : request.choices.find((choice) => choice.kind === "allow_once")?.index ?? null,
      (chunk) => onMessage({ data: { type: "output", text: chunk } }),
      (status) => onMessage({ data: { type: "status", text: status } }),
    ));
    assert.equal(run.status, "completed");
    assert.equal(run.exitCode, 0);
    assert.match(run.output, /\[Dynamic Router\]/);
    assert.match(run.output, /AGENT PERMISSION REQUEST/);
    assert.doesNotMatch(run.output, /ORCHESTRATOR_EVENT/);
    assert.doesNotMatch(elements.get("output")?.textContent ?? "", /ORCHESTRATOR_EVENT/);
    assert.match(run.summary, /OFFLINE_AGENT_APPROVED/);
    assert.match(readFileSync(sandbox.agents[0].capture, "utf8"), /Implement this task in the temporary sandbox/);

    onMessage({ data: { type: "append", message: { role: "user", text: task } } });
    onMessage({ data: { type: "append", message: { role: "assistant", text: run.summary } } });
    const rendered = elements.get("messages");
    assert.ok(rendered);
    assert.equal(rendered.children.length, 2);
    assert.equal(rendered.children[1].children[1].textContent, run.summary);
    assert.match(elements.get("output")?.textContent ?? "", /\[Dynamic Router\]/);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("UI runs require an explicit task-start decision before any agent launches", async () => {
  const sandbox = createSandbox([{ name: "copilot", mode: "approval" }]);
  const approvals: ApprovalRequest[] = [];
  try {
    const run = await runOrchestratorTask({
      ...runOptions(sandbox, "approval start test", async (request) => {
        approvals.push(request);
        return 1;
      }),
      uiMode: true,
    });
    assert.equal(run.status, "completed");
    assert.equal(approvals[0]?.kind, "start");
    assert.match(approvals[0]?.title ?? "", /start/i);
    assert.equal(approvals[1]?.kind, "tool");
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("chat interface exposes explicit Ask First and Auto-Approve Safe execution policies", () => {
  const html = createWebviewHtml("vscode-webview-resource:", "test-nonce");
  assert.match(html, /Ask First/);
  assert.match(html, /Auto-Approve Safe/);
  assert.doesNotMatch(html, /data-perm="safe_auto"|Autopilot|Safe Read-Only Auto/);
});

test("denying a tool permission stops the run before the next agent starts", async () => {
  const sandbox = createSandbox([
    { name: "cline-test-openrouter-deny", mode: "deny" },
    { name: "cline-test-openrouter-complete", mode: "complete" },
  ]);
  try {
    const run = await runOrchestratorTask(runOptions(sandbox, "denial test", async (request) => {
      if (request.kind === "start") return 1;
      return request.choices.find((choice) => /reject/i.test(choice.kind))?.index ?? null;
    }));
    assert.equal(run.status, "stopped_by_user_denial");
    assert.match(run.output, /No other agent will be used to bypass/);
    assert.equal(existsSync(sandbox.agents[1].capture), false);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("handoff preserves the original task and prior-agent context", async () => {
  const sandbox = createSandbox([
    { name: "cline-test-openrouter-handoff", mode: "handoff" },
    { name: "cline-test-openrouter-complete", mode: "edit" },
  ]);
  try {
    const task = "Add a local test and preserve prior work.";
    const run = await runOrchestratorTask(runOptions(sandbox, task, async () => 1));
    assert.equal(run.status, "completed");
    assert.match(run.output, /requested handoff; capturing structured checkpoint/);
    const secondPrompt = readFileSync(sandbox.agents[1].capture, "utf8");
    assert.match(secondPrompt, /Add a local test and preserve prior work/);
    assert.match(secondPrompt, /MANDATORY HANDOFF CONTEXT FROM PREVIOUS AGENT/);
    assert.match(secondPrompt, /\[STRUCTURED HANDOFF CHECKPOINT\]/);
    assert.match(secondPrompt, /cline-test-openrouter-handoff/);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("safety guard blocks dangerous actions without launching a fallback agent", async () => {
  const sandbox = createSandbox([
    { name: "cline-test-openrouter-safety", mode: "safety_block" },
    { name: "cline-test-openrouter-complete", mode: "complete" },
  ]);
  try {
    let toolApprovalRequested = false;
    const run = await runOrchestratorTask(runOptions(sandbox, "safety test", async (request) => {
      if (request.kind === "tool") toolApprovalRequested = true;
      return 1;
    }));
    assert.equal(run.status, "stopped_by_safety_guard");
    assert.match(run.output, /SAFETY INTERCEPTOR: BLOCKED/);
    assert.equal(toolApprovalRequested, false);
    assert.equal(existsSync(sandbox.agents[1].capture), false);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("orchestrator run lock prevents state collisions from concurrent CLI processes", async () => {
  const sandbox = createSandbox([{ name: "copilot", mode: "complete" }]);
  let releaseStart: (() => void) | undefined;
  let reachedStart: (() => void) | undefined;
  const started = new Promise<void>((resolve) => {
    reachedStart = resolve;
  });
  const hold = new Promise<number | null>((resolve) => {
    releaseStart = () => resolve(1);
  });
  try {
    const first = runOrchestratorTask(runOptions(sandbox, "lock owner", async (request) => {
      if (request.kind === "start") {
        reachedStart?.();
        return hold;
      }
      return 1;
    }));
    await started;
    const second = await runOrchestratorTask(runOptions(sandbox, "lock owner", async () => {
      throw new Error("A second process must not request approval.");
    }));
    assert.equal(second.status, "failed_without_state");
    assert.match(second.output, /Another orchestrator run is active/);
    assert.match(second.summary, /No agent was launched/);
    releaseStart?.();
    assert.equal((await first).status, "completed");
  } finally {
    releaseStart?.();
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("spawn failures are reported without a fallback success", async () => {
  const sandbox = createSandbox([{ name: "copilot", mode: "complete" }]);
  try {
    await assert.rejects(runOrchestratorTask({
      ...runOptions(sandbox, "spawn failure", async () => 1),
      pythonExecutable: path.join(sandbox.root, "missing-python.exe"),
    }), /Orchestrator process error/);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true });
  }
});

test("credential-like values are rejected and redacted", () => {
  const credential = "sk-or-v1-1234567890abcdefghijklmnop";
  assert.equal(redactSecrets(`Failure for ${credential}`), "Failure for [REDACTED]");
  assert.throws(() => validateChatMessage(`authorization: ${credential}`), /credential/i);
  assert.equal(redactSecrets("--api-key provider-secret-123"), "[REDACTED]");
  assert.doesNotMatch(redactSecrets("Authorization: Bearer abcdefghijklmnop"), /abcdefghijklmnop/);
});

test("chat run gate rejects overlapping requests and releases after completion", async () => {
  const gate = new ChatRunGate();
  let release: (() => void) | undefined;
  const first = gate.run(() => new Promise<void>((resolve) => {
    release = resolve;
  }));
  await assert.rejects(gate.run(async () => "second"), /already running/i);
  release?.();
  await first;
  assert.equal(await gate.run(async () => "third"), "third");
});

test("user cancellation is persisted only to the matching run and history", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "orchestrator-cancel-state-test-"));
  const app = path.join(root, "app");
  const project = path.join(root, "project");
  const statePath = path.join(app, "state", "latest.json");
  mkdirSync(path.dirname(statePath), { recursive: true });
  mkdirSync(path.join(app, "logs"), { recursive: true });
  const runningState = {
    run_id: "run-cancel-test",
    status: "running",
    original_task: "cancel this test run",
    project_path: project,
    active_agent: "copilot",
    active_agent_label: "Offline Copilot",
    active_attempt_number: 1,
    active_agent_started_at: new Date(Date.now() - 1000).toISOString(),
    attempts: [],
    events: [{ event_id: 4, run_id: "run-cancel-test", event_type: "agent_attempt_started" }],
  };
  writeFileSync(statePath, JSON.stringify(runningState), "utf8");

  const cancelled = await markRunCancelledState(
    statePath,
    "run-cancel-test",
    "cancel this test run",
    project,
  );
  assert.equal(cancelled?.status, "cancelled_by_user");
  assert.equal(cancelled?.attempts?.at(-1)?.outcome, "cancelled_by_user");
  assert.equal(cancelled?.events?.at(-1)?.event_type, "run_cancelled");
  assert.equal(JSON.parse(readFileSync(statePath, "utf8")).status, "cancelled_by_user");
  assert.equal(
    JSON.parse(readFileSync(path.join(app, "logs", "run-run-cancel-test.json"), "utf8")).status,
    "cancelled_by_user",
  );

  const unrelatedState = { ...runningState, run_id: "run-unrelated", status: "running" };
  writeFileSync(statePath, JSON.stringify(unrelatedState), "utf8");
  const stale = await markRunCancelledState(
    statePath,
    "run-cancel-test",
    "cancel this test run",
    project,
  );
  assert.equal(stale, undefined);
  assert.equal(JSON.parse(readFileSync(statePath, "utf8")).run_id, "run-unrelated");
  assert.equal(JSON.parse(readFileSync(statePath, "utf8")).status, "running");
  rmSync(root, { recursive: true, force: true });
});

test("live step, text and token events are surfaced and do not use up the output limit", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "orchestrator-chat-telemetry-"));
  try {
    const script = path.join(root, "orchestrator.py");
    writeFileSync(script, `import json
def ev(**e): print(json.dumps(e), flush=True)
def usage(phase, out, estimated): ev(type="token_usage", provider="groq", model="m", input_tokens=10, output_tokens=out, total_tokens=10 + out, session_total_tokens=10 + out, estimated=estimated, phase=phase)
ev(type="agent_step", id="step-1-1", kind="think", label="Thinking", detail="groq/m", status="running", elapsed_ms=0)
usage("preflight", 0, True)
for _ in range(12): ev(type="text_delta", delta="x" * 100_000, provider="groq", model="m")
usage("streaming", 5, True)
usage("final", 7, False)
ev(type="agent_step", id="step-1-1", kind="think", label="Thinking", detail="groq/m", status="done", elapsed_ms=12)
print("Status: completed", flush=True)
`, "utf8");
    const steps: Array<{ id: string; status: string; kind: string }> = [];
    const usages: Array<{ phase: string; estimated: boolean; totalTokens: number }> = [];
    let preview = "";
    const result = await runOrchestratorTask({
      ...runOptions({ app: root, project: root }, "Say hello", async () => 0),
      uiMode: true,
      onActivityStep: (step) => steps.push(step),
      onTokenUsage: (usage) => usages.push(usage),
      onTextDelta: (delta) => { preview += delta; },
    });
    assert.deepEqual(
      steps.filter((step) => step.id === "step-1-1").map((step) => `${step.kind}:${step.status}`),
      ["thinking:running", "thinking:done"],
    );
    assert.deepEqual(
      usages.map((usage) => [usage.phase, usage.totalTokens, usage.estimated]),
      [["preflight", 10, true], ["streaming", 15, true], ["final", 17, false]],
    );
    assert.equal(preview.length, 1_200_000);
    assert.equal(result.exitCode, 0);
    assert.doesNotMatch(result.output, /text_delta|xxxx/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("stopping a run ends the agent process and frees the run lock", async () => {
  const sandbox = createSandbox([{ name: "hang-agent", mode: "approval" }]);
  try {
    const pidFile = path.join(sandbox.root, "agent.pid");
    const mock = path.join(sandbox.app, "mock_acp_agent.py");
    // The approval mode waits forever for an answer, which keeps the agent alive until it is stopped.
    writeFileSync(mock, readFileSync(mock, "utf8").replace(/\r\n/g, "\n").replace(
      "    mode, capture_path = sys.argv[1:3]\n",
      `    mode, capture_path = sys.argv[1:3]\n    import os; Path(${JSON.stringify(pidFile)}).write_text(str(os.getpid()))\n`,
    ), "utf8");
    let child: Parameters<typeof terminateChildProcessTree>[0] | undefined;
    let approvals = 0;
    await runOrchestratorTask({
      ...runOptions(sandbox, "Check the sandbox", async (request) => {
        approvals += 1;
        if (request.kind === "start") return 0;
        assert.ok(child);
        terminateChildProcessTree(child);
        return null;
      }),
      processRef: (proc) => { child = proc; },
      wasCancelled: () => approvals > 1,
    }).catch(() => undefined);
    assert.ok(existsSync(pidFile), "the agent process was running when Stop was pressed");
    const agentPid = Number(readFileSync(pidFile, "utf8"));
    const deadline = Date.now() + 5000;
    while (isProcessAlive(agentPid) && Date.now() < deadline) await new Promise((done) => setTimeout(done, 50));
    assert.equal(isProcessAlive(agentPid), false, "no orphaned agent process");
    const lock = spawnSync(pythonExecutable, ["-c",
      "import sys; sys.path.insert(0, sys.argv[1]); import orchestrator as o\nwith o.orchestrator_run_lock(): print('free')",
      sandbox.app], { encoding: "utf8", timeout: 15000 });
    assert.match(lock.stdout, /free/, lock.stderr);
  } finally {
    rmSync(sandbox.root, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
});
