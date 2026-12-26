import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { createWebviewHtml } from "../src/webviewContent";

class FakeElement {
  className = "";
  textContent = "";
  title = "";
  value = "";
  disabled = false;
  open = false;
  scrollTop = 0;
  readonly scrollHeight = 32;
  readonly children: FakeElement[] = [];
  readonly listeners = new Map<string, (e?: any) => void>();
  readonly dataset: Record<string, string> = {};
  readonly style: Record<string, string> = {};
  readonly attributes: Record<string, string> = {};
  innerHTML = "";

  get lastElementChild(): FakeElement | null {
    return this.children.length > 0 ? this.children[this.children.length - 1] : null;
  }

  setAttribute(name: string, value: string): void {
    this.attributes[name] = value;
  }

  querySelectorAll(selector: string): FakeElement[] {
    const result: FakeElement[] = [];
    const collect = (el: FakeElement) => {
      for (const child of el.children) {
        if (
          selector === "button" ||
          child.className.includes(selector.replace(".", "")) ||
          child.dataset[selector.replace(/[\[\]]/g, "")] !== undefined
        ) {
          result.push(child);
        }
        collect(child);
      }
    };
    collect(this);
    return result;
  }

  querySelector(selector: string): FakeElement | undefined {
    for (const child of this.children) {
      if (
        child.className.includes(selector.replace(".", "")) ||
        selector.includes("span") ||
        selector.includes("button")
      ) {
        return child;
      }
      const found = child.querySelector(selector);
      if (found) return found;
    }
    return undefined;
  }

  addEventListener(name: string, listener: (e?: any) => void): void {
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

  classList = {
    add: (cls: string) => {
      if (!this.className.includes(cls)) this.className += ` ${cls}`;
    },
    remove: (cls: string) => {
      this.className = this.className.replace(cls, "").trim();
    },
    toggle: (cls: string, force?: boolean) => {
      const has = this.className.includes(cls);
      const should = force !== undefined ? force : !has;
      if (should && !has) this.className += ` ${cls}`;
      if (!should && has) this.className = this.className.replace(cls, "").trim();
    },
    contains: (cls: string) => this.className.includes(cls),
  };
}

function setupWebview() {
  const html = createWebviewHtml("vscode-webview-resource:", "test-nonce-copilot");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script);

  const elements = new Map(
    ["messages", "prompt", "send", "clear", "status", "output", "activity"]
      .map((id) => [id, new FakeElement()]),
  );

  const extraElements = new Map<string, FakeElement>();
  function getExtra(id: string) {
    if (!extraElements.has(id)) {
      extraElements.set(id, new FakeElement());
    }
    return extraElements.get(id)!;
  }

  const posted: Array<any> = [];
  const windowListeners = new Map<string, (event: { data?: unknown }) => void>();
  const document = {
    getElementById: (id: string) => {
      const element = elements.get(id);
      assert.ok(element, `missing test element ${id}`);
      return element;
    },
    querySelector: (sel: string) => {
      if (sel.startsWith("#")) {
        return getExtra(sel.slice(1));
      }
      return new FakeElement();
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
      postMessage: (value: any) => posted.push(value),
    }),
    document,
    window,
    FileReader: class {
      onload?: (event: { target: { result: string } }) => void;
      readAsDataURL() {
        this.onload?.({ target: { result: "data:image/png;base64,YWJj" } });
      }
    },
  });

  const onMessage = windowListeners.get("message");
  assert.ok(onMessage);

  return { html, elements, getExtra, onMessage, posted };
}

test("HTML contains unified Workflow/Policy popover, model optimizer, banner, and target path bar", () => {
  const { html } = setupWebview();
  // Diagnostic banner & persistent target path bar
  assert.match(html, /id="diagnostic-banner"/);
  assert.match(html, /id="diagnostic-reset-btn"/);
  assert.match(html, /id="target-path-bar"/);
  assert.match(html, /id="target-path-value"/);

  // Unified Workflow & Execution Policy popover (no overlapping Interactive + Auto-Approve triggers)
  assert.match(html, /id="mode-policy-popover"/);
  assert.match(html, /data-workflow="agent"/);
  assert.match(html, /data-workflow="plan"/);
  assert.match(html, /data-workflow="ask"/);
  assert.doesNotMatch(html, /Ctrl\+Shift\+I/);
  assert.match(html, /data-policy="ask_before_edits"/);
  assert.match(html, /data-policy="auto_approve_safe"/);
  assert.match(html, /Ask First/);
  assert.match(html, /Auto-Approve Safe/);
  assert.doesNotMatch(html, /data-exec="autopilot"|data-perm="safe_auto"/);
  assert.match(html, /id="mode-policy-trigger"/);
  assert.match(html, /id="mode-policy-label"/);

  // Dead/duplicate controls removed
  assert.doesNotMatch(html, /id="mic-btn"/);
  assert.doesNotMatch(html, /id="clear"/);
  assert.doesNotMatch(html, /GitHub Copilot CLI/);
  assert.doesNotMatch(html, /Cohere Command R\+/);
  assert.doesNotMatch(html, /window\.prompt\(/);
  assert.doesNotMatch(html, /codicon-refresh/);

  // Telemetry bar & synced Model Optimizer popover
  assert.match(html, /id="telemetry-bar"/);
  assert.match(html, /id="telemetry-model-pill"/);
  assert.match(html, /id="telemetry-turn"/);
  assert.match(html, /id="telemetry-session"/);
  assert.match(html, /id="model-optimizer-popover"/);
  assert.match(html, /data-tier="standard"/);
  assert.match(html, /data-tier="high"/);
  assert.match(html, /data-tier="max"/);
  // Models come from config.json at run time, so none is written into the page.
  assert.match(html, /id="preferred-agent-list"/);
  assert.doesNotMatch(html, /data-agent="cline-/);

  // Toolbar triggers & settings
  assert.match(html, /id="settings-btn"/);
  assert.match(html, /id="attach-btn"/);
  assert.match(html, /id="model-optimizer-trigger"/);
  assert.match(html, /id="context-chips-bar"/);
  assert.match(html, /id="active-editor-pill"/);
  assert.match(html, /placeholder="Chat with Orchestrator"/);
  assert.match(html, /Include output from the last command run with Orchestrator Chat/);
});

test("settings button opens the extension settings page", () => {
  const { getExtra, posted } = setupWebview();
  getExtra("settings-btn").listeners.get("click")?.();
  assert.equal(posted.some((message) => message.type === "openSettings"), true);
});

test("pasting an image attaches its data to the next task payload", () => {
  const { elements, posted } = setupWebview();
  const prompt = elements.get("prompt")!;
  const paste = prompt.listeners.get("paste");
  assert.ok(paste);
  paste({
    clipboardData: {
      items: [{
        type: "image/png",
        getAsFile: () => ({ name: "clipboard.png" }),
      }],
    },
  });

  prompt.value = "Describe this screenshot";
  elements.get("send")!.listeners.get("click")?.();
  const sent = posted.find((message) => message.type === "send");
  assert.equal(sent.attachedFiles.length, 1);
  assert.equal(sent.attachedFiles[0].type, "image");
  assert.equal(sent.attachedFiles[0].data, "data:image/png;base64,YWJj");
});

test("telemetry bar updates live model and token counts, and failover/error notices render inline", () => {
  const { elements, getExtra, onMessage } = setupWebview();

  onMessage({
    data: {
      type: "activeModel",
      info: { agent: "cline-groq-llama3", label: "Groq (Llama 3.3 70B)", provider: "groq", model: "llama-3.3-70b-versatile" },
    },
  });
  assert.match(getExtra("telemetry-model-pill").textContent, /^Groq · llama-3\.3-70b-versatile$/);

  onMessage({
    data: {
      type: "tokenUsage",
      totals: {
        turn: { input: 900, output: 500, total: 1400, estimated: false },
        session: { input: 4000, output: 1200, total: 5200, estimated: true },
      },
    },
  });
  assert.equal(getExtra("telemetry-turn").textContent, "Turn: 1.4k");
  assert.equal(getExtra("telemetry-turn-split").textContent, "(900 in / 500 out)");
  assert.equal(getExtra("telemetry-session").textContent, "Session: ~5.2k");

  onMessage({
    data: {
      type: "providerError",
      error: { agent: "cline-nemotron-ultra", provider: "openrouter", model: "nvidia/nemotron-3-ultra:free", statusCode: 429, category: "rate_limit", reason: "HTTP 429: Rate limit exceeded" },
    },
  });
  const messages = elements.get("messages")!;
  assert.equal(messages.children.length, 1);
  assert.match(messages.children[0].className, /inline-notice-error/);

  // Failover from same provider upgrades the preceding error notice in place
  onMessage({
    data: {
      type: "failoverEvent",
      event: { fromAgent: "cline-nemotron-ultra", fromProvider: "openrouter", fromModel: "nvidia/nemotron-3-ultra:free", toAgent: "cline-groq-llama3", toProvider: "groq", toModel: "llama-3.3-70b-versatile", toLabel: "Groq (Llama 3.3 70B)", statusCode: 429, reason: "HTTP 429: Rate limit exceeded" },
    },
  });
  assert.equal(messages.children.length, 1);
  assert.match(messages.children[0].className, /inline-notice-failover/);
  assert.match(messages.children[0].children[0].textContent, /^OpenRouter 429 → Groq$/);
});

test("session rename button posts requestRenameSession round-trip instead of window.prompt", () => {
  const { getExtra, onMessage, posted } = setupWebview();

  onMessage({
    data: {
      type: "sessionsList",
      activeSessionId: "sess-1",
      sessions: [{ id: "sess-1", title: "My Session" }],
    },
  });

  const sessionsList = getExtra("sessions-list");
  assert.equal(sessionsList.children.length, 1);
  const actions = sessionsList.children[0].children[1];
  const renameBtn = actions.children[0];
  renameBtn.listeners.get("click")?.({ stopPropagation() {} });

  const req = posted.find((m) => m.type === "requestRenameSession");
  assert.ok(req);
  assert.equal(req.sessionId, "sess-1");
  assert.equal(req.currentTitle, "My Session");
});

test("availableModels populates preferred-agent-list dynamically", () => {
  const { getExtra, onMessage } = setupWebview();
  onMessage({
    data: {
      type: "availableModels",
      models: [
        { id: "cline-cohere-direct", label: "Cohere API (North Mini Code 1.0)", provider: "cohere", model: "north-mini-code-1-0" },
      ],
    },
  });
  const list = getExtra("preferred-agent-list");
  assert.equal(list.children.length, 2); // Auto + 1 model
  assert.equal(list.children[1].dataset.agent, "cline-cohere-direct");
});

test("loadEnabledModelsFromConfig filters disabled models and keeps configured labels", () => {
  const { loadEnabledModelsFromConfig } = require("../src/chatBackend");
  const dir = mkdtempSync(join(tmpdir(), "orchestrator-models-"));
  let models: any[];
  try {
    writeFileSync(join(dir, "config.json"), JSON.stringify({ agents: [
      { name: "kiro", enabled: false },
      { name: "copilot", enabled: false },
      { name: "cline-ling-3.0-flash", enabled: false },
      { name: "cline-cohere-direct", enabled: true, label: "Cohere API (North Mini Code 1.0)" },
    ] }));
    models = loadEnabledModelsFromConfig(join(dir, "orchestrator.py"));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
  assert.equal(models.length, 1);
  assert.equal(models.some((m: any) => m.id === "copilot"), false);
  assert.equal(models.some((m: any) => m.id === "kiro"), false);
  assert.equal(models.some((m: any) => m.id === "cline-ling-3.0-flash"), false);
  const cohere = models.find((m: any) => m.id === "cline-cohere-direct");
  assert.ok(cohere);
  assert.equal(cohere.label, "Cohere API (North Mini Code 1.0)");

  // Repo config.json must expose enabled models in the exact Best-Models-First order.
  const repoModels = loadEnabledModelsFromConfig(join(__dirname, "..", "..", "..", "orchestrator.py"));
  assert.deepEqual(repoModels.map((m: any) => m.id), [
    "cline-gemini-flash",
    "copilot",
    "cline-groq-llama3",
    "cline-cloudflare-glm47-flash",
    "cline-nvidia-evaluation",
    "cline-free-router",
    "cline-cohere-direct",
    "cline-ollama-vega",
    "cline-ollama-coder",
    "cline-ollama-qwen",
  ]);
});

test("handles activeEditor opt-in pill and submits includeActiveEditor false until toggled on", () => {
  const { elements, getExtra, onMessage, posted } = setupWebview();

  // Active editor notification from extension
  onMessage({
    data: {
      type: "activeEditor",
      editor: {
        name: "orchestrator.py",
        relativePath: "orchestrator.py",
        fsPath: "C:\\AI-Agent-Orchestrator\\orchestrator.py",
        selection: "10-25",
        content: "def run(): pass",
      },
    },
  });

  const activePill = getExtra("active-editor-pill");
  assert.equal((activePill as any).hidden, false);
  const activeLabel = getExtra("active-editor-pill-label");
  assert.match(activeLabel.textContent, /^\+ Active file: orchestrator\.py:10-25/);
  assert.equal(activePill.classList.contains("active-pill"), false);

  // Files attached notification
  onMessage({
    data: {
      type: "filesAttached",
      files: [
        {
          name: "config.json",
          relativePath: "config.json",
          fsPath: "C:\\AI-Agent-Orchestrator\\config.json",
          content: '{"agents": []}',
        },
      ],
    },
  });

  // First send without toggling pill -> includeActiveEditor is false (opt-in)
  const prompt = elements.get("prompt")!;
  prompt.value = "Inspect configuration and run smoke test";
  const send = elements.get("send")!;
  send.listeners.get("click")?.();

  const sendMsg = posted.find((p) => p.type === "send");
  assert.ok(sendMsg);
  assert.equal(sendMsg.text, "Inspect configuration and run smoke test");
  assert.equal(sendMsg.workflow, "agent");
  assert.equal(sendMsg.executionPolicy, "auto_approve_safe");
  assert.equal(sendMsg.chatMode, "agent");
  assert.equal(sendMsg.executionMode, "interactive");
  assert.equal(sendMsg.optimizeTier, "standard");
  assert.equal(sendMsg.permissions, "safe_auto");
  assert.equal(sendMsg.includeActiveEditor, false);
  assert.equal(sendMsg.attachedFiles.length, 1);
  assert.equal(sendMsg.attachedFiles[0].name, "config.json");
  assert.equal(JSON.stringify(sendMsg).includes("def run(): pass"), false);

  // Toggle active editor pill ON -> next send has includeActiveEditor true
  activePill.listeners.get("click")?.();
  assert.equal(activePill.classList.contains("active-pill"), true);
  assert.match(activeLabel.textContent, /✓ Active file: orchestrator\.py:10-25/);
  prompt.value = "Explain active file";
  send.listeners.get("click")?.();
  const secondSend = posted.filter((p) => p.type === "send")[1];
  assert.equal(secondSend.includeActiveEditor, true);
});

test("renders modified file chips and triggers openFile and openDiff", () => {
  const { elements, onMessage, posted } = setupWebview();

  onMessage({
    data: {
      type: "streamEnd",
      text: "I updated the files as requested.",
      error: false,
      filesChanged: [
        { path: "fibonacci.py", status: "modified" },
        { path: "test_fib.py", status: "added" },
      ],
    },
  });

  const messages = elements.get("messages")!;
  assert.equal(messages.children.length, 1);
  const assistantBubble = messages.children[0];

  // The changed files box is rendered in the assistant message
  const box = assistantBubble.children.find((c) => c.className === "changed-files-box");
  assert.ok(box, "changed-files-box rendered");
  assert.match(box.children[0].textContent, /Files Changed \(2\)/);

  const firstRow = box.children[1];
  assert.equal(firstRow.className, "file-chip-row");
  const info = firstRow.children[0];
  const actions = firstRow.children[1];

  // Badge is first, file path is second
  assert.equal(info.children[0].textContent, "MODIFIED");
  const nameSpan = info.children[1];
  nameSpan.listeners.get("click")?.();
  assert.equal(posted[posted.length - 1].type, "openFile");
  assert.equal(posted[posted.length - 1].path, "fibonacci.py");

  // Click View Diff opens diff
  const diffBtn = actions.children[1];
  diffBtn.listeners.get("click")?.();
  assert.equal(posted[posted.length - 1].type, "openDiff");
  assert.equal(posted[posted.length - 1].path, "fibonacci.py");

  // Without a known earlier version there is nothing to accept or revert
  assert.equal(actions.children.length, 2);
});

test("resolveOrchestratorScriptPath resolves correctly and never looks in .vscode/extensions", () => {
  const { resolveOrchestratorScriptPath } = require("../src/chatBackend");
  const installedRoot = "C:\\Users\\heman\\.vscode\\extensions\\orchestrator-chat";
  const resolved = resolveOrchestratorScriptPath(installedRoot);
  assert.equal(resolved, "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py");
  assert.equal(resolved.includes(".vscode\\extensions\\orchestrator.py"), false);

  const custom = resolveOrchestratorScriptPath(installedRoot, "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py");
  assert.equal(custom, "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py");
});

test("chatBackend parses backend_info and telemetry events above the catch-all JSON consumer", async () => {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const { runOrchestratorTask } = require("../src/chatBackend");

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "orch-telemetry-test-"));
  const orchDir = path.join(tmpRoot, "orch");
  const projDir = path.join(tmpRoot, "proj");
  fs.mkdirSync(orchDir, { recursive: true });
  fs.mkdirSync(projDir, { recursive: true });

  const mockScript = path.join(orchDir, "orchestrator.py");
  fs.writeFileSync(
    mockScript,
    [
      "import json",
      'print(json.dumps({"type": "backend_info", "backend_path": __file__, "sha256": "deadbeef12345678"}), flush=True)',
      'print(json.dumps({"type": "active_model", "agent": "cline-groq-llama3", "label": "Groq (Llama 3.3 70B)", "provider": "groq", "model": "llama-3.3-70b-versatile"}), flush=True)',
      'print(json.dumps({"type": "token_usage", "agent": "cline-groq-llama3", "provider": "groq", "model": "llama-3.3-70b-versatile", "prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200}), flush=True)',
      'print(json.dumps({"type": "provider_error", "agent": "cline-nemotron-ultra", "provider": "openrouter", "model": "nvidia/nemotron:free", "status_code": 429, "category": "rate_limit", "reason": "HTTP 429: Rate limit"}), flush=True)',
      'print(json.dumps({"type": "failover_event", "from_agent": "cline-nemotron-ultra", "from_provider": "openrouter", "from_model": "nvidia/nemotron:free", "to_agent": "cline-groq-llama3", "to_provider": "groq", "to_model": "llama-3.3-70b-versatile", "to_label": "Groq (Llama 3.3 70B)", "status_code": 429, "reason": "HTTP 429: Rate limit"}), flush=True)',
      'print(json.dumps({"type": "unknown_internal_event", "foo": "bar"}), flush=True)',
      'print("All done.", flush=True)',
    ].join("\n"),
    "utf8",
  );

  const backendInfos: any[] = [];
  const activeModels: any[] = [];
  const tokenUsages: any[] = [];
  const providerErrors: any[] = [];
  const failovers: any[] = [];

  try {
    const res = await runOrchestratorTask({
      pythonExecutable: "python",
      orchestratorScript: mockScript,
      projectPath: projDir,
      task: "telemetry test",
      uiMode: true,
      permissions: "manual",
      onBackendInfo: (i: any) => backendInfos.push(i),
      onActiveModel: (m: any) => activeModels.push(m),
      onTokenUsage: (u: any) => tokenUsages.push(u),
      onProviderError: (e: any) => providerErrors.push(e),
      onFailover: (f: any) => failovers.push(f),
      onApproval: async () => 1,
    });
    assert.equal(res.exitCode, 0);
    assert.equal(backendInfos.length, 1);
    assert.equal(backendInfos[0].sha256, "deadbeef12345678");
    assert.equal(activeModels.length, 1);
    assert.equal(activeModels[0].provider, "groq");
    assert.equal(activeModels[0].model, "llama-3.3-70b-versatile");
    assert.equal(tokenUsages.length, 1);
    assert.equal(tokenUsages[0].totalTokens, 200);
    assert.equal(providerErrors.length, 1);
    assert.equal(providerErrors[0].statusCode, 429);
    assert.equal(failovers.length, 1);
    assert.equal(failovers[0].fromProvider, "openrouter");
    assert.equal(failovers[0].toProvider, "groq");
    assert.equal(res.summary.includes("unknown_internal_event"), false);
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

