import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";

/** Any member that a test does not need: callable, and every property is the same again. */
const anything: any = new Proxy(function () {} as any, {
  get: (_target, key) => (key === "then" || typeof key === "symbol" ? undefined : anything),
  apply: () => anything,
  construct: () => ({}),
});

function withFallback<T extends object>(members: T): any {
  return new Proxy(members, { get: (target: any, key) => (key in target ? target[key] : anything) });
}

// Fails over once, streams a reply, then waits for a "go" file before it finishes.
const FAKE_BACKEND = String.raw`
import json, os, sys, time
def emit(**event):
    print(json.dumps(event), flush=True)
here = os.path.dirname(os.path.abspath(__file__))
route = {"agent": "cline-a", "provider": "openrouter", "model": "nvidia/nemotron:free"}
groq = {"agent": "cline-b", "provider": "groq", "model": "gpt-oss-120b"}
emit(type="active_model", label="Nemotron", **route)
emit(type="agent_step", id="s1", kind="route", label="Routing", detail="openrouter/nvidia/nemotron:free", status="running")
emit(type="token_usage", phase="preflight", input_tokens=1000, output_tokens=0, total_tokens=1000, estimated=True, **route)
emit(type="agent_step", id="t1", kind="think", label="Reading the request", detail="", status="running")
emit(type="text_delta", delta="[TOKEN_DEPLETED] HALF A DRAFT")
emit(type="agent_step", id="t1", kind="think", label="Reading the request", detail="", status="error")
emit(type="provider_error", status_code=429, category="rate_limit", reason="Rate limit", **route)
emit(type="failover_event", from_agent="cline-a", from_provider="openrouter", from_model="m", to_agent="cline-b",
     to_provider="groq", to_model="gpt-oss-120b", to_label="Groq", status_code=429, reason="Rate limit")
emit(type="active_model", label="Groq", **groq)
emit(type="token_usage", phase="preflight", input_tokens=1200, output_tokens=0, total_tokens=1200, estimated=True, **groq)
emit(type="agent_step", id="t2", kind="think", label="Reading the request", detail="", status="running")
emit(type="text_delta", delta="FIRST WORKING STEP")
emit(type="agent_step", id="t2", kind="think", label="Reading the request", detail="", status="done")
print(json.dumps({"type": "answer_reset"}), flush=True)
emit(type="agent_step", id="t3", kind="think", label="Continuing (step 2)", detail="", status="running")
emit(type="text_delta", delta="Hello ")
emit(type="text_delta", delta="world")
emit(type="token_usage", phase="streaming", input_tokens=1200, output_tokens=5, total_tokens=1205, estimated=True, **groq)
deadline = time.time() + 20
while not os.path.exists(os.path.join(here, "go")):
    if time.time() > deadline:
        sys.exit(3)
    time.sleep(0.02)
emit(type="token_usage", phase="final", input_tokens=1400, output_tokens=410, total_tokens=1810, estimated=False, **groq)
project = os.path.join(os.path.dirname(here), "project")
files = [os.path.join(project, "app.py"), os.path.join(project, "new.py")]
emit(type="stage_file", path=files[0], content="x = 2\n")
emit(type="stage_file", path=files[1], content="y = 1\n")
emit(type="agent_step", id="v1", kind="verify", label="Running the project's tests", detail="pytest", status="running")
emit(type="agent_step", id="v1", kind="verify", label="Tests failed", detail="1 failed", status="error", output="E   assert 6 == 5")
emit(type="agent_step", id="v2", kind="verify", label="No test suite found", detail="", status="warning")
emit(type="files_changed", files=[{"path": files[0], "status": "modified"}, {"path": files[1], "status": "created"},
     {"path": os.path.join(project, "untouched.py"), "status": "added"}])
print("Hello world, all done.", flush=True)
`;

async function waitFor<T>(what: string, find: () => T | undefined | false): Promise<T> {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    const found = find();
    if (found) return found;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  throw new Error(`Timed out waiting for ${what}`);
}

test("extension forwards live events, restores exact totals, and accepts or reverts single files", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "vega-host-test-"));
  const project = path.join(root, "project");
  const backend = path.join(root, "backend");
  fs.mkdirSync(project);
  fs.mkdirSync(backend);
  const app = path.join(project, "app.py");
  const created = path.join(project, "new.py");
  fs.writeFileSync(app, "x = 1\n");
  // Uncommitted before the turn: the backend lists it, but this turn did not change it.
  fs.writeFileSync(path.join(project, "untouched.py"), "z = 1\n");
  fs.writeFileSync(path.join(backend, "orchestrator.py"), FAKE_BACKEND);
  fs.writeFileSync(path.join(backend, "config.json"), '{"agents": []}');

  const settings: Record<string, unknown> = {
    pythonPath: "python",
    orchestratorPath: path.join(backend, "orchestrator.py"),
    autoApprove: true,
  };
  const file = (fsPath: string) => ({ fsPath, scheme: "file", path: fsPath });
  const trashed: string[] = [];
  const executed: string[] = [];
  const saved = new Map<string, unknown>();
  let provider: any;
  const vscode = withFallback({
    Uri: { file, parse: file },
    workspace: withFallback({
      workspaceFolders: [{ uri: file(project) }],
      textDocuments: [],
      getConfiguration: () => ({ get: (key: string, fallback: unknown) => settings[key] ?? fallback, update: async () => {} }),
      fs: {
        delete: async (uri: any, options: any) => {
          assert.equal(options.useTrash, true);
          trashed.push(uri.fsPath);
          fs.unlinkSync(uri.fsPath);
        },
        writeFile: async (uri: any, data: Uint8Array) => fs.writeFileSync(uri.fsPath, data),
      },
    }),
    window: withFallback({
      activeTextEditor: undefined,
      activeTerminal: undefined,
      createStatusBarItem: () => ({ show() {}, dispose() {} }),
      registerWebviewViewProvider: (_id: string, value: unknown) => {
        provider = value;
        return { dispose() {} };
      },
    }),
    commands: withFallback({ executeCommand: async (id: string) => { executed.push(id); }, registerCommand: () => ({ dispose() {} }) }),
    EventEmitter: class { event = () => ({ dispose() {} }); fire() {} dispose() {} },
  });

  const loader = require("node:module");
  const originalLoad = loader._load;
  loader._load = function (request: string, ...rest: unknown[]) {
    return request === "vscode" ? vscode : originalLoad.call(this, request, ...rest);
  };

  const context = {
    extensionUri: file(root),
    extensionPath: root,
    subscriptions: [] as Array<{ dispose?(): void }>,
    workspaceState: {
      get: (key: string, fallback: unknown) => saved.get(key) ?? fallback,
      update: async (key: string, value: unknown) => { saved.set(key, JSON.parse(JSON.stringify(value))); },
    },
  };

  try {
    require("../src/extension").activate(context);
    const posted: any[] = [];
    let send: (message: unknown) => void = () => {};
    provider.resolveWebviewView({
      webview: {
        cspSource: "test:",
        onDidReceiveMessage: (listener: typeof send) => { send = listener; },
        postMessage: async (message: unknown) => { posted.push(JSON.parse(JSON.stringify(message))); return true; },
      },
      onDidDispose() {},
    });
    const last = (type: string) => [...posted].reverse().find((message) => message.type === type);

    send({ type: "ready" });
    assert.equal(last("restore").live, undefined);
    send({
      type: "send", text: "Say hello", workflow: "agent", executionPolicy: "auto_approve_safe", chatMode: "agent",
      executionMode: "interactive", optimizeTier: "standard", preferredAgent: "", permissions: "safe_auto",
      includeActiveEditor: false, attachedFiles: [],
    });

    // The backend is still running here: it waits for the "go" file.
    await waitFor("live tokens", () => last("tokenUsage")?.totals.turn.output === 5);
    assert.equal(last("streamEnd"), undefined);
    const lastReset = posted.map((message) => message.type).lastIndexOf("streamReset");
    const previews = posted.slice(lastReset).filter((message) => message.type === "streamPreview").map((message) => message.text);
    assert.equal(previews.join(""), "Hello world");
    const labels = last("activityStep").steps.map((item: any) => item.label);
    assert.ok(labels.includes("Routed to OpenRouter"), labels.join());
    assert.equal(labels.filter((label: string) => label === "OpenRouter 429 → Groq").length, 1);
    assert.equal(last("activeModel").info.provider, "groq");

    // Reloading the webview in the middle of a run loses nothing.
    send({ type: "ready" });
    const midRun = last("restore");
    assert.equal(midRun.busy, true);
    assert.equal(midRun.live.preview, "Hello world");
    assert.ok(midRun.live.steps.length >= 2);
    assert.deepEqual(midRun.tokenUsage, last("tokenUsage").totals);

    fs.writeFileSync(path.join(backend, "go"), "");
    const end = await waitFor("the end of the turn", () => last("streamEnd"));
    assert.equal(end.turn.outcome, "completed", end.text);
    // Unfinished drafts are kept under the step that wrote them, never in the answer.
    assert.doesNotMatch(end.text, /DRAFT|WORKING STEP|TOKEN_DEPLETED/);
    const drafts = last("activityStep").steps.map((item: any) => item.outputPreview ?? "").join("|");
    assert.match(drafts, /HALF A DRAFT/);
    assert.match(drafts, /FIRST WORKING STEP/);
    const testRuns = last("activityStep").steps.filter((item: any) => /^v\d$/.test(item.id));
    assert.deepEqual(testRuns.map((item: any) => [item.label, item.status, item.outputPreview]), [
      ["Tests failed", "error", "E   assert 6 == 5"],
      ["No test suite found", "warning", undefined],
    ]);
    // 1000 estimated for the request that failed, plus the exact count of the one that answered.
    assert.deepEqual(end.turn.tokens, { input: 2400, output: 410, total: 2810, estimated: true });
    assert.deepEqual(end.filesChanged.map((item: any) => [path.basename(item.path), item.status, item.review]), [
      ["app.py", "modified", "pending"],
      ["new.py", "created", "pending"],
    ]);
    assert.equal(fs.readFileSync(app, "utf8"), "x = 1\n");
    await waitFor("idle", () => last("busy")?.value === false);
    // This command switches the sidebar to the Explorer, which hides the chat.
    assert.ok(!executed.includes("workbench.files.action.refreshFilesExplorer"));

    // The saved state of a review run is a normal pause until the last staged file is decided.
    const statePath = path.join(backend, "state", "latest.json");
    const savedStatus = () => JSON.parse(fs.readFileSync(statePath, "utf8")).status;
    const saveReviewPause = () => {
      fs.mkdirSync(path.dirname(statePath), { recursive: true });
      fs.writeFileSync(statePath, JSON.stringify({
        run_id: "r1", status: "needs_user", pid: 0, attempts: [{ agent: "cline-b", staged_files: [app, created] }],
      }));
    };
    saveReviewPause();
    await waitFor("the review status", () => last("orchestratorState")?.state.kind === "review_pending");
    assert.equal(last("orchestratorState").state.banner, undefined);

    const reviewed = (filePath: string, review: string) => () =>
      last("fileReview")?.path === filePath && last("fileReview")?.review === review;
    send({ type: "acceptFile", path: app });
    await waitFor("app.py accepted", reviewed(app, "accepted"));
    assert.equal(fs.readFileSync(app, "utf8"), "x = 2\n");
    assert.equal(fs.existsSync(created), false);
    send({ type: "revertFile", path: app });
    await waitFor("app.py reverted", reviewed(app, "reverted"));
    assert.equal(fs.readFileSync(app, "utf8"), "x = 1\n");
    assert.equal(savedStatus(), "needs_user");

    send({ type: "acceptFile", path: created });
    await waitFor("new.py accepted", reviewed(created, "accepted"));
    await waitFor("the review to be closed", () => savedStatus() === "idle");
    await waitFor("the ready status", () => last("orchestratorState")?.state.footerText === "Ready.");
    assert.equal(fs.readFileSync(created, "utf8"), "y = 1\n");
    send({ type: "revertFile", path: created });
    await waitFor("new.py reverted", reviewed(created, "reverted"));
    assert.deepEqual(trashed, [created]);

    for (const [type, content] of [["REJECT_ALL", "x = 1\n"], ["ACCEPT_ALL", "x = 9\n"]]) {
      saveReviewPause();
      provider.pendingChanges.stageFile(app, "x = 9\n");
      send({ type });
      await waitFor(`the review to be closed by ${type}`, () => savedStatus() === "idle");
      assert.equal(fs.readFileSync(app, "utf8"), content);
    }

    // Totals survive leaving the chat and coming back.
    const sessionId = last("sessionsList").activeSessionId;
    const totals = last("tokenUsage").totals;
    send({ type: "newSession" });
    await waitFor("a new chat", () => last("restore")?.tokenUsage.session.total === 0);
    send({ type: "switchSession", sessionId });
    await waitFor("the first chat", () => last("restore")?.messages.length === 2);
    assert.deepEqual(last("restore").tokenUsage, totals);
  } finally {
    loader._load = originalLoad;
    context.subscriptions.forEach((item) => item?.dispose?.());
    fs.rmSync(root, { recursive: true, force: true });
  }
});
