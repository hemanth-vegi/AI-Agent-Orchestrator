import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import {
  classifyToolActionRisk,
  clearStagedReviewState,
  deriveOrchestratorState,
  formatDisplayFilePath,
  isPathOutsideWorkspace,
  resetOrchestratorRunState,
} from "../src/chatBackend";
import { PendingChangesManager } from "../src/pendingChangesManager";
import { createWebviewHtml } from "../src/webviewContent";

class FakeElement {
  className = "";
  textContent = "";
  title = "";
  value = "";
  type = "";
  disabled = false;
  open = false;
  scrollTop = 0;
  readonly scrollHeight = 40;
  parentNode: FakeElement | null = null;
  lastElementChild: FakeElement | undefined;
  readonly children: FakeElement[] = [];
  readonly listeners = new Map<string, Array<(e?: any) => void>>();
  readonly dataset: Record<string, string> = {};
  readonly style: Record<string, string> = {};
  innerHTML = "";

  get firstChild(): FakeElement | undefined {
    return this.children[0];
  }

  querySelector(selector: string): FakeElement | undefined {
    if (selector === ".content") {
      return this.children.find((c) => c.className.split(" ").includes("content"));
    }
    return undefined;
  }

  querySelectorAll(): FakeElement[] {
    return [];
  }

  addEventListener(name: string, listener: (e?: any) => void): void {
    const list = this.listeners.get(name) || [];
    list.push(listener);
    this.listeners.set(name, list);
  }

  click(): void {
    for (const fn of this.listeners.get("click") || []) fn({ stopPropagation() {} });
  }

  append(...nodes: FakeElement[]): void {
    for (const node of nodes) {
      node.parentNode = this;
      this.children.push(node);
      this.lastElementChild = node;
    }
  }

  appendChild(node: FakeElement): FakeElement {
    // Like the real DOM, adding a node again moves it.
    node.parentNode?.removeChild(node);
    node.parentNode = this;
    this.children.push(node);
    this.lastElementChild = node;
    return node;
  }

  insertBefore(node: FakeElement, ref: FakeElement): FakeElement {
    node.parentNode = this;
    const idx = this.children.indexOf(ref);
    if (idx >= 0) this.children.splice(idx, 0, node);
    else this.children.push(node);
    return node;
  }

  removeChild(node: FakeElement): FakeElement {
    const idx = this.children.indexOf(node);
    if (idx >= 0) this.children.splice(idx, 1);
    node.parentNode = null;
    return node;
  }

  classList = {
    add: (cls: string) => {
      if (!this.className.split(" ").includes(cls)) {
        this.className += (this.className ? " " : "") + cls;
      }
    },
    remove: (cls: string) => {
      this.className = this.className.split(" ").filter((c) => c !== cls).join(" ");
    },
    contains: (cls: string) => this.className.split(" ").includes(cls),
    toggle: (cls: string, force?: boolean) => {
      const has = this.className.split(" ").includes(cls);
      const should = force !== undefined ? force : !has;
      if (should && !has) this.classList.add(cls);
      if (!should && has) this.classList.remove(cls);
    },
  };
}

function setupWebview() {
  const html = createWebviewHtml("vscode-webview-resource:", "nonce-ux-test");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script);

  const byId = new Map<string, FakeElement>();
  const getOrCreate = (id: string) => {
    if (!byId.has(id)) byId.set(id, new FakeElement());
    return byId.get(id)!;
  };
  const posted: any[] = [];
  const winListeners = new Map<string, (ev: { data?: unknown }) => void>();

  const document = {
    getElementById: (id: string) => getOrCreate(id),
    querySelector: (sel: string) => (sel.startsWith("#") ? getOrCreate(sel.slice(1)) : null),
    createElement: () => new FakeElement(),
  };
  const window = {
    addEventListener: (name: string, fn: (ev: { data?: unknown }) => void) => {
      winListeners.set(name, fn);
    },
  };

  runInNewContext(script, {
    acquireVsCodeApi: () => ({ postMessage: (v: any) => posted.push(v) }),
    document,
    window,
  });

  const onMessage = winListeners.get("message");
  assert.ok(onMessage);
  return { getOrCreate, onMessage, posted, html };
}

test("deriveOrchestratorState keeps status bar and footer unified on stale safety-guard block", () => {
  const derived = deriveOrchestratorState(
    {
      run_id: "20261217-160416",
      status: "stopped_by_safety_guard",
      pid: 999999,
      latest_event: {
        sanitized_reason: "Command safety guard blocked a tool request; fallback stopped.",
        agent_name: "cline-cloudflare-glm47-flash",
        timestamp: "2026-12-17T16:50:13+05:30",
      },
    },
    { isBusy: false, isProcessAliveFn: () => false },
  );

  assert.equal(derived.kind, "stopped_by_safety_guard");
  assert.equal(derived.isStale, true);
  assert.match(derived.statusBarText, /Blocked by Safety/i);
  assert.match(derived.footerText, /Blocked by Safety/i);
  assert.notEqual(derived.footerText, "Ready.");
  assert.equal(derived.statusBarBg, "error");
  assert.ok(derived.banner);
  assert.equal(derived.banner?.canReset, true);
  assert.match(derived.banner!.reason, /safety guard blocked/i);
  assert.match(derived.banner!.detail ?? "", /cline-cloudflare-glm47-flash/);
});

test("deriveOrchestratorState surfaces stale needs_user with diagnostic banner and Reset State", () => {
  const derived = deriveOrchestratorState(
    {
      run_id: "run-stale-approval",
      status: "needs_user",
      pid: 888888,
      pending_approval: { stage: "tool_action" },
    },
    { isBusy: false, isProcessAliveFn: () => false },
  );

  assert.equal(derived.kind, "approval_needed");
  assert.equal(derived.isStale, true);
  assert.match(derived.statusBarText, /Stale Approval/i);
  assert.match(derived.footerText, /Stale approval/i);
  assert.ok(derived.banner);
  assert.equal(derived.banner?.canReset, true);
});

const reviewPause = {
  run_id: "run-review",
  status: "needs_user",
  pid: 888888,
  finished_at: "2026-12-27T10:54:50+05:30",
  events: [{ event_id: 20 }],
  attempts: [
    { agent: "cline-groq-llama3", staged_files: [] },
    { agent: "cline-cohere-direct", staged_files: [path.resolve("a.py"), path.resolve("b.py")] },
  ],
};
const deadProcess = { isBusy: false, isProcessAliveFn: () => false };

test("a finished review run is not stale, but a dead running or approval-waiting one is", () => {
  for (const hasStagedChanges of [true, undefined]) {
    const review = deriveOrchestratorState(reviewPause, { ...deadProcess, hasStagedChanges });
    assert.equal(review.kind, "review_pending");
    assert.equal(review.isStale, false);
    assert.equal(review.banner, undefined);
    assert.equal(review.footerText, "Changes ready for review");
    assert.doesNotMatch(review.statusBarText + review.tooltip, /stale|reset/i);
  }
  // Staged files do not survive a reload, so there is nothing left to review.
  const reloaded = deriveOrchestratorState(reviewPause, { ...deadProcess, hasStagedChanges: false });
  assert.equal(reloaded.footerText, "Ready.");
  assert.equal(reloaded.banner, undefined);

  const crashed = deriveOrchestratorState({ ...reviewPause, status: "running" }, { ...deadProcess, hasStagedChanges: true });
  assert.equal(crashed.kind, "stale_lock");
  assert.equal(crashed.banner?.title, "Stale Run Lock Detected");

  const orphaned = deriveOrchestratorState(
    { ...reviewPause, pending_approval: { stage: "tool_action" } }, { ...deadProcess, hasStagedChanges: true });
  assert.equal(orphaned.isStale, true);
  assert.equal(orphaned.footerText, "Stale approval — reset state");
});

test("clearStagedReviewState ends only the review pause of the reviewed files", async () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "vega-review-"));
  const file = path.join(dir, "latest.json");
  const write = (state: unknown) => writeFileSync(file, `\uFEFF${JSON.stringify(state)}`);
  try {
    for (const other of [
      { ...reviewPause, status: "running" },
      { ...reviewPause, status: "completed" },
      { ...reviewPause, pending_approval: { stage: "tool_action" } },
    ]) {
      write(other);
      assert.equal(await clearStagedReviewState(file, [path.resolve("a.py")]), false);
    }
    write(reviewPause);
    assert.equal(await clearStagedReviewState(file, [path.resolve("other.py")]), false);
    assert.equal(await clearStagedReviewState(path.join(dir, "missing.json"), [path.resolve("a.py")]), false);

    assert.equal(await clearStagedReviewState(file, [path.resolve("a.py")]), true);
    const saved = JSON.parse(readFileSync(file, "utf8"));
    assert.equal(saved.status, "idle");
    assert.equal(saved.previous_status, "needs_user");
    assert.equal(saved.latest_event.event_type, "review_resolved");
    assert.equal(saved.latest_event.event_id, 21);
    assert.equal(saved.attempts.length, 2);
    assert.equal(deriveOrchestratorState(saved, deadProcess).footerText, "Ready.");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("deriveOrchestratorState reports idle Ready when completed", () => {
  const derived = deriveOrchestratorState(
    { run_id: "run-ok", status: "completed", pid: 1234 },
    { isBusy: false, isProcessAliveFn: () => false },
  );
  assert.equal(derived.kind, "idle");
  assert.equal(derived.footerText, "Ready.");
  assert.equal(derived.banner, undefined);
});

test("classifyToolActionRisk pauses for destructive commands and outside-workspace writes", () => {
  const ws = "C:\\ai-video-studio";
  assert.equal(classifyToolActionRisk("npm test", ws).requiresApproval, false);
  assert.equal(classifyToolActionRisk("pytest tests/", ws).requiresApproval, false);
  assert.equal(classifyToolActionRisk("rm -rf node_modules", ws).requiresApproval, true);
  assert.equal(classifyToolActionRisk("git reset --hard HEAD", ws).requiresApproval, true);
  assert.equal(classifyToolActionRisk("Remove-Item -Recurse -Force dist", ws).requiresApproval, true);

  const outside = classifyToolActionRisk("Set-Content C:\\Users\\heman\\Downloads\\note.txt hello", ws);
  assert.equal(outside.requiresApproval, true);
  assert.equal(outside.outsideWorkspace, true);
});

test("formatDisplayFilePath shows relative paths inside workspace and full absolute path outside", () => {
  const ws = "C:\\ai-video-studio";
  const inside = formatDisplayFilePath("C:\\ai-video-studio\\4_Studio\\app.ts", ws);
  assert.equal(inside.outsideWorkspace, false);
  assert.equal(inside.displayPath, path.join("4_Studio", "app.ts"));

  const outside = formatDisplayFilePath("C:\\Users\\heman\\Downloads\\report.py", ws);
  assert.equal(outside.outsideWorkspace, true);
  assert.equal(outside.displayPath, path.resolve("C:\\Users\\heman\\Downloads\\report.py"));
  assert.equal(isPathOutsideWorkspace("relative/file.py", ws), false);
});

test("PendingChangesManager pre-edit snapshot computes real +added/-removed diff stats", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "vega-snap-test-"));
  try {
    const file = path.join(dir, "sample.py");
    writeFileSync(file, "line1\nline2\nline3\n", "utf8");
    const mgr = new PendingChangesManager();
    mgr.captureSnapshot(file);
    writeFileSync(file, "line1\nline2_changed\nline3\nline4\n", "utf8");
    const stats = mgr.getDiffStatsForFile(file);
    assert.equal(stats.inferredStatus, "modified");
    assert.equal(stats.additions, 2);
    assert.equal(stats.deletions, 1);

    const newFile = path.join(dir, "created.py");
    mgr.captureSnapshot(newFile);
    writeFileSync(newFile, "a = 1\nb = 2\n", "utf8");
    const createdStats = mgr.getDiffStatsForFile(newFile);
    assert.equal(createdStats.inferredStatus, "created");
    assert.equal(createdStats.additions, 2);
    assert.equal(createdStats.deletions, 0);
    mgr.dispose();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("resetOrchestratorRunState handles UTF-8 BOM and clears stale stopped_by_safety_guard", async () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "vega-reset-test-"));
  try {
    const stateDir = path.join(dir, "state");
    mkdirSync(stateDir, { recursive: true });
    const latestPath = path.join(stateDir, "latest.json");
    const lockPath = path.join(stateDir, "orchestrator.run.lock");
    writeFileSync(lockPath, "1", "utf8");
    writeFileSync(
      latestPath,
      "\uFEFF" + JSON.stringify({ status: "stopped_by_safety_guard", active_agent: "demo", error: "blocked" }),
      "utf8",
    );
    const res = await resetOrchestratorRunState(path.join(dir, "orchestrator.py"));
    assert.equal(res.success, true);
    const after = JSON.parse(readFileSync(latestPath, "utf8"));
    assert.equal(after.status, "idle");
    assert.equal(after.previous_status, "stopped_by_safety_guard");
    assert.equal(after.active_agent, undefined);
    assert.equal(after.error, undefined);
    assert.equal(after.latest_event.event_type, "run_reset");
    assert.equal(after.latest_event.current_status, "idle");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("webview renders diagnostic banner + Reset State, target path bar, activity timeline, and Files Changed card", () => {
  const { getOrCreate, onMessage, posted } = setupWebview();

  // Diagnostic state banner & unified footer status
  onMessage({
    data: {
      type: "orchestratorState",
      state: {
        kind: "stopped_by_safety_guard",
        rawStatus: "stopped_by_safety_guard",
        statusBarText: "$(shield) Orchestrator: Blocked by Safety (Stale)",
        statusBarBg: "error",
        footerText: "Blocked by Safety (stale)",
        tooltip: "Blocked",
        isStale: true,
        banner: {
          severity: "error",
          title: "Stale State: Previous Run Blocked by Safety Guard",
          reason: "Command safety guard blocked a tool request.",
          runId: "20261217-160416",
          canReset: true,
        },
      },
    },
  });
  assert.equal(getOrCreate("status").textContent, "Blocked by Safety (stale)");
  assert.equal(getOrCreate("diagnostic-banner").classList.contains("open"), true);
  assert.match(getOrCreate("diagnostic-banner-reason").textContent, /safety guard blocked/i);
  getOrCreate("diagnostic-reset-btn").click();
  assert.equal(posted[posted.length - 1].type, "resetState");

  // Persistent target path bar
  onMessage({
    data: {
      type: "workspaceInfo",
      targetPath: "C:\\ai-video-studio",
      workspaceRoot: "C:\\ai-video-studio",
      source: "workspace",
    },
  });
  assert.equal(getOrCreate("target-path-value").textContent, "ai-video-studio");
  assert.match(getOrCreate("target-path-value").title, /C:\\ai-video-studio/);

  // Live activity timeline + Files Changed card with Outside workspace tag & line counts
  onMessage({ data: { type: "streamStart" } });
  onMessage({
    data: {
      type: "activityStep",
      steps: [
        { id: "s1", kind: "thinking", label: "Thinking / Planning", status: "done" },
        { id: "s2", kind: "read", label: "Reading src/app.ts", path: "src/app.ts", status: "done" },
        {
          id: "s3",
          kind: "create",
          label: "Creating C:\\Users\\heman\\Downloads\\out.py",
          path: "C:\\Users\\heman\\Downloads\\out.py",
          outsideWorkspace: true,
          status: "done",
        },
        {
          id: "s4",
          kind: "run",
          label: "Running pytest",
          command: "pytest",
          exitCode: 0,
          outputPreview: "4 passed in 0.2s",
          status: "done",
        },
      ],
    },
  });
  onMessage({
    data: {
      type: "streamEnd",
      text: "All done.",
      error: false,
      filesChanged: [
        {
          path: "C:\\Users\\heman\\Downloads\\out.py",
          status: "created",
          additions: 12,
          deletions: 0,
          outsideWorkspace: true,
          displayPath: "C:\\Users\\heman\\Downloads\\out.py",
        },
      ],
    },
  });

  const article = getOrCreate("messages").children[0];
  const timeline = article.children.find((c) => c.className === "activity-timeline");
  assert.ok(timeline, "collapsible activity timeline rendered inside assistant turn");
  assert.equal(timeline.open, false, "timeline collapses on streamEnd");

  const card = article.children.find((c) => c.className === "changed-files-box");
  assert.ok(card, "Files Changed card rendered");
  assert.equal(card.children[0].textContent, "Files Changed (1)");
  const rowInfo = card.children[1].children[0];
  assert.equal(rowInfo.children[0].textContent, "CREATED");
  assert.equal(rowInfo.children[1].textContent, "C:\\Users\\heman\\Downloads\\out.py");
  assert.equal(rowInfo.children[2].textContent, "Outside workspace");
  assert.equal(rowInfo.children[3].children[0].textContent, "+12");
  assert.equal(rowInfo.children[3].children[1].textContent, "-0");
  const rowActions = card.children[1].children[1];
  assert.deepEqual(
    rowActions.children.map((b) => b.textContent),
    ["Open", "Diff"],
  );
  rowInfo.children[2].click();
  assert.equal(posted[posted.length - 1].type, "revealInExplorer");
});

test("page uses only local, nonce-protected code and no blocking dialogs", () => {
  const { html } = setupWebview();
  assert.doesNotMatch(html, /\son[a-z]+\s*=\s*["']/i, "no inline event handlers");
  assert.doesNotMatch(html, /\sstyle\s*=\s*["']/i, "no inline styles");
  assert.doesNotMatch(html, /<(?:link|script)[^>]+(?:href|src)=/i);
  assert.doesNotMatch(html, /\burl\(|@import|codicon/);
  assert.match(html, /default-src 'none'; style-src [^;]*'nonce-nonce-ux-test'; script-src 'nonce-nonce-ux-test';/);

  const source = path.resolve(__dirname, "..", "..", "src");
  for (const name of ["extension.ts", "webviewScript.ts"]) {
    const code = readFileSync(path.join(source, name), "utf8");
    assert.doesNotMatch(code, /modal:\s*true|await\s+vscode\.window\.showWarningMessage|window\.(?:prompt|confirm|alert)\(/, name);
  }
});

test("live card, token strip, and Send button follow a turn from start to finish", () => {
  const { getOrCreate, onMessage, posted } = setupWebview();
  const tokens = (total: number, estimated: boolean) => ({ input: total - 10, output: 10, total, estimated });

  onMessage({ data: { type: "busy", value: true } });
  onMessage({ data: { type: "streamStart", startedAt: Date.now() } });
  assert.equal((getOrCreate("empty-state") as any).hidden, true);
  assert.equal(getOrCreate("send").classList.contains("is-running"), true);
  assert.equal(getOrCreate("new-chat-btn").disabled, true);

  onMessage({ data: { type: "activeModel", info: { provider: "openrouter", model: "nvidia/nemotron" } } });
  onMessage({ data: { type: "tokenUsage", totals: { turn: tokens(1400, true), session: tokens(5200, true) } } });
  onMessage({ data: { type: "activityStep", steps: [{ id: "r", kind: "route", label: "Routed to OpenRouter", status: "done" }] } });
  onMessage({ data: { type: "streamPreview", text: "Hello **wor" } });

  const article = getOrCreate("messages").children[0];
  const card = article.children[1];
  assert.equal(card.open, true);
  assert.match(card.children[0].children[1].textContent, /^Working · \d+\.\ds · OpenRouter · ~1\.4k tok$/);
  const rows = () => card.children[1].children.map((row) => row.children[0].children[1].textContent);
  assert.deepEqual(rows(), ["Routed to OpenRouter", "Writing response..."]);
  assert.equal(getOrCreate("telemetry-turn").textContent, "Turn: ~1.4k");

  getOrCreate("send").click();
  assert.equal(posted[posted.length - 1].type, "stop");

  onMessage({
    data: {
      type: "streamEnd",
      text: "Hello **world**",
      turn: { outcome: "completed", durationMs: 6800, tokens: tokens(1900, false) },
      activitySteps: [{ id: "r", kind: "route", label: "Routed to OpenRouter", status: "done" }],
    },
  });
  onMessage({ data: { type: "busy", value: false } });
  assert.equal(card.open, false);
  assert.equal(card.children[0].children[1].textContent, "Completed in 6.8s · 1 step · 1.9k tok");
  assert.match(article.children[2].innerHTML, /<strong>world<\/strong>/);
  assert.equal(getOrCreate("send").classList.contains("is-running"), false);
});

test("staged files offer Accept and Revert until a decision is made", () => {
  const { getOrCreate, onMessage, posted } = setupWebview();
  onMessage({ data: { type: "streamStart" } });
  onMessage({
    data: { type: "streamEnd", text: "Done.", filesChanged: [{ path: "a.py", status: "modified", additions: 3, deletions: 1, review: "pending" }] },
  });
  const box = getOrCreate("messages").children[0].children.find((c) => c.className === "changed-files-box")!;
  const buttons = () => box.children[1].children[1].children;
  assert.deepEqual(buttons().map((b) => b.textContent), ["Open", "Diff", "Accept", "Revert"]);
  buttons()[2].click();
  assert.equal(posted[posted.length - 1].type, "acceptFile");
  assert.equal(posted[posted.length - 1].path, "a.py");

  onMessage({ data: { type: "fileReview", path: "a.py", review: "accepted", undoable: true } });
  assert.deepEqual(buttons().map((b) => b.textContent), ["Open", "Diff", "Revert", "Accepted"]);
  onMessage({ data: { type: "streamStart" } });
  assert.deepEqual(buttons().map((b) => b.textContent), ["Open", "Diff", "Accepted"]);
});
