import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { PendingChangesManager } from "../src/pendingChangesManager";
import { createWebviewHtml } from "../src/webviewContent";

function makeTempDir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), "vega-staged-test-"));
}

test("Test 1 & Test 2: staging 3 files leaves disk untouched, and Reject All clears buffer without writing", () => {
  const dir = makeTempDir();
  try {
    const mgr = new PendingChangesManager();
    const file1 = path.join(dir, "existing.py");
    const file2 = path.join(dir, "nested", "new_module.py");
    const file3 = path.join(dir, "readme.md");

    // Pre-populate existing.py on disk
    fs.writeFileSync(file1, "PORT = 8000\nDEBUG = False\n", "utf8");

    // Stage 3 file modifications (mix of replace + write)
    const r1 = mgr.stageReplace(file1, "PORT = 8000", "PORT = 9000\nHOST = '127.0.0.1'");
    const r2 = mgr.stageFile(file2, "def greet():\n    return 'hello'\n");
    const r3 = mgr.stageFile(file3, "# Project\nGenerated docs.\n");

    assert.equal(r1.ok, true);
    assert.equal(r1.message, "File changes staged for user review.");
    assert.equal(r2.ok, true);
    assert.equal(r3.ok, true);

    // Verify disk remains completely untouched during generation
    assert.equal(fs.readFileSync(file1, "utf8"), "PORT = 8000\nDEBUG = False\n");
    assert.equal(fs.existsSync(file2), false);
    assert.equal(fs.existsSync(file3), false);

    // Verify summary counts & diff stats
    const summary = mgr.getSummary();
    assert.equal(summary.modifiedCount, 3);
    assert.equal(summary.files.length, 3);
    assert.ok(summary.totalAdditions >= 5);
    assert.equal(summary.totalDeletions, 1);

    // Test 2: Reject All
    const discarded = mgr.discardAll();
    assert.equal(discarded.discardedCount, 3);
    assert.equal(mgr.hasStagedChanges(), false);
    assert.equal(mgr.getSummary().modifiedCount, 0);

    // Disk must remain completely untouched after Reject All
    assert.equal(fs.readFileSync(file1, "utf8"), "PORT = 8000\nDEBUG = False\n");
    assert.equal(fs.existsSync(file2), false);
    assert.equal(fs.existsSync(file3), false);

    mgr.dispose();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Test 3: Accept All writes all 3 staged files simultaneously and clears buffer", () => {
  const dir = makeTempDir();
  try {
    const mgr = new PendingChangesManager();
    const file1 = path.join(dir, "app.py");
    const file2 = path.join(dir, "sub", "utils.py");
    const file3 = path.join(dir, "config.json");

    fs.writeFileSync(file1, "x = 1\n", "utf8");

    mgr.stageFile(file1, "x = 2\ny = 3\n");
    mgr.stageFile(file2, "def add(a, b):\n    return a + b\n");
    mgr.stageFile(file3, '{"ok": true}\n');

    // Disk untouched before Accept All
    assert.equal(fs.readFileSync(file1, "utf8"), "x = 1\n");
    assert.equal(fs.existsSync(file2), false);
    assert.equal(fs.existsSync(file3), false);

    // Accept All
    const committed = mgr.commitAll();
    assert.equal(committed.committedCount, 3);
    assert.equal(mgr.hasStagedChanges(), false);

    // All 3 files written simultaneously with exact content
    assert.equal(fs.readFileSync(file1, "utf8"), "x = 2\ny = 3\n");
    assert.equal(fs.readFileSync(file2, "utf8"), "def add(a, b):\n    return a + b\n");
    assert.equal(fs.readFileSync(file3, "utf8"), '{"ok": true}\n');

    mgr.dispose();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Edge case: modified file deleted on disk mid-generation degrades safely and commits cleanly", () => {
  const dir = makeTempDir();
  try {
    const mgr = new PendingChangesManager();
    const target = path.join(dir, "ephemeral.py");
    fs.writeFileSync(target, "old = True\n", "utf8");

    mgr.stageFile(target, "old = False\nnew = True\n");

    // Simulate user/process deleting file mid-generation
    fs.unlinkSync(target);
    assert.equal(fs.existsSync(target), false);

    // Original baseline preserved and summary flags diskMissing cleanly without throwing
    assert.equal(mgr.getOriginalContent(target), "old = True\n");
    const summary = mgr.getSummary();
    assert.equal(summary.modifiedCount, 1);
    assert.equal(summary.details[0].diskMissing, true);

    // Accept All recreates the file cleanly
    const res = mgr.commitAll();
    assert.equal(res.committedCount, 1);
    assert.equal(fs.readFileSync(target, "utf8"), "old = False\nnew = True\n");

    // dispose clears listeners & staged map cleanly
    let called = 0;
    mgr.onDidChange(() => { called += 1; });
    mgr.dispose();
    mgr.discardAll();
    assert.equal(called, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Webview UI: SHOW_DIFF_REVIEW renders summary, openStagedDiff, ACCEPT_ALL, REJECT_ALL, and HIDE_DIFF_REVIEW", () => {
  const html = createWebviewHtml("vscode-webview-resource:", "nonce-diff-test");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script, "webview script must exist");
  assert.match(html, /id="diff-review-panel"/);
  assert.match(html, /id="diff-file-count"/);
  assert.match(html, /id="btn-reject-all"/);
  assert.match(html, /id="btn-accept-all"/);

  class FakeEl {
    className = "hidden";
    textContent = "";
    innerHTML = "";
    title = "";
    value = "";
    disabled = false;
    scrollTop = 0;
    scrollHeight = 10;
    readonly children: FakeEl[] = [];
    readonly style: Record<string, string> = {};
    readonly dataset: Record<string, string> = {};
    readonly listeners = new Map<string, () => void>();
    addEventListener(name: string, fn: () => void) { this.listeners.set(name, fn); }
    append(...nodes: FakeEl[]) { this.children.push(...nodes); }
    appendChild(node: FakeEl) { this.children.push(node); }
    replaceChildren() { this.children.length = 0; }
    querySelectorAll() { return []; }
    querySelector() { return undefined; }
    classList = {
      add: (c: string) => { if (!this.className.split(" ").includes(c)) this.className = `${this.className} ${c}`.trim(); },
      remove: (c: string) => { this.className = this.className.split(" ").filter((x) => x !== c).join(" "); },
      toggle: (c: string, force?: boolean) => {
        const has = this.className.split(" ").includes(c);
        const next = force !== undefined ? force : !has;
        if (next) this.classList.add(c); else this.classList.remove(c);
      },
      contains: (c: string) => this.className.split(" ").includes(c),
    };
  }

  const map = new Map<string, FakeEl>();
  const getOrCreate = (id: string) => {
    if (!map.has(id)) map.set(id, new FakeEl());
    return map.get(id)!;
  };
  const posted: Array<any> = [];
  const winListeners = new Map<string, (ev: { data?: unknown }) => void>();

  runInNewContext(script, {
    acquireVsCodeApi: () => ({ postMessage: (v: any) => posted.push(v) }),
    document: {
      getElementById: (id: string) => getOrCreate(id),
      querySelector: (sel: string) => sel.startsWith("#") ? getOrCreate(sel.slice(1)) : new FakeEl(),
      createElement: () => new FakeEl(),
    },
    window: {
      addEventListener: (name: string, fn: (ev: { data?: unknown }) => void) => winListeners.set(name, fn),
    },
  });

  const onMessage = winListeners.get("message")!;
  onMessage({
    data: {
      type: "SHOW_DIFF_REVIEW",
      summary: {
        modifiedCount: 3,
        totalAdditions: 12,
        totalDeletions: 2,
        files: ["C:\\work\\a.py", "C:\\work\\b.py", "C:\\work\\c.py"],
        details: [
          { filePath: "C:\\work\\a.py", name: "a.py", status: "modified", additions: 4, deletions: 2, diskMissing: false },
          { filePath: "C:\\work\\b.py", name: "b.py", status: "added", additions: 5, deletions: 0, diskMissing: false },
          { filePath: "C:\\work\\c.py", name: "c.py", status: "added", additions: 3, deletions: 0, diskMissing: false },
        ],
      },
    },
  });

  const panel = getOrCreate("diff-review-panel");
  const countEl = getOrCreate("diff-file-count");
  const listEl = getOrCreate("diff-file-list");
  assert.equal(panel.classList.contains("hidden"), false);
  assert.equal(countEl.textContent, "3 files changed");
  assert.equal(listEl.children.length, 3);

  // Clicking first file row emits openStagedDiff
  listEl.children[0].listeners.get("click")?.();
  assert.equal(posted[posted.length - 1].type, "openStagedDiff");
  assert.equal(posted[posted.length - 1].path, "C:\\work\\a.py");

  // Clicking Reject All emits REJECT_ALL
  getOrCreate("btn-reject-all").listeners.get("click")?.();
  assert.equal(posted[posted.length - 1].type, "REJECT_ALL");

  // Clicking Accept All emits ACCEPT_ALL
  getOrCreate("btn-accept-all").listeners.get("click")?.();
  assert.equal(posted[posted.length - 1].type, "ACCEPT_ALL");

  // HIDE_DIFF_REVIEW hides panel and clears list
  onMessage({ data: { type: "HIDE_DIFF_REVIEW", action: "accepted", count: 3 } });
  assert.equal(panel.classList.contains("hidden"), true);
  assert.equal(listEl.children.length, 0);
});

test("single files can be accepted, discarded, and undone without losing later edits", () => {
  const dir = makeTempDir();
  try {
    const mgr = new PendingChangesManager();
    const edited = path.join(dir, "edited.bin");
    const created = path.join(dir, "created.py");
    const original = Buffer.from([0xff, 0xfe, 0x41, 0x0d, 0x0a]);
    fs.writeFileSync(edited, original);
    mgr.stageFile(edited, "new\n");
    mgr.stageFile(created, "a = 1\n");

    assert.equal(mgr.commitFile(edited), true);
    assert.equal(fs.readFileSync(edited, "utf8"), "new\n");
    assert.equal(fs.existsSync(created), false);
    assert.equal(mgr.getSummary().modifiedCount, 1);

    const plan = mgr.planUndo(edited);
    assert.ok(plan.ok && plan.restore?.equals(original), "the exact original bytes come back");

    fs.writeFileSync(edited, "changed by the user\n");
    assert.equal(mgr.canUndo(edited), false);

    assert.equal(mgr.discardFile(created), true);
    assert.equal(mgr.discardFile(created), false);
    assert.equal(mgr.hasStagedChanges(), false);
    assert.equal(mgr.canUndo(created), false);
    mgr.dispose();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
