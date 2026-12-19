import assert from "node:assert/strict";
import * as path from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import {
  collapseDuplicateProseLines,
  dedupeChangedFiles,
  normalizeChangedFilePath,
  resolveChangedFileStatuses,
  shouldSkipStreamChunk,
} from "../src/chatBackend";
import { createWebviewHtml } from "../src/webviewContent";

const GLITCH_SENTENCE = "Now let me run the script to verify it works.";

function extractWebviewScript(): string {
  const html = createWebviewHtml("vscode-webview-resource:", "nonce-ui-fix-test");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script, "webview script must exist");
  return script;
}

class FakeEl {
  className = "";
  textContent = "";
  innerHTML = "";
  title = "";
  type = "";
  disabled = false;
  scrollTop = 0;
  scrollHeight = 10;
  lastElementChild: FakeEl | undefined = undefined;
  parentNode: FakeEl | null = null;
  readonly children: FakeEl[] = [];
  readonly style: Record<string, string> = {};
  readonly dataset: Record<string, string> = {};
  readonly listeners = new Map<string, Array<() => void>>();

  get firstChild(): FakeEl | undefined {
    return this.children[0];
  }

  querySelector(): FakeEl | undefined {
    return undefined;
  }

  querySelectorAll(): FakeEl[] {
    return [];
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
      if (force === undefined ? has : !force) {
        this.classList.remove(cls);
      } else {
        this.classList.add(cls);
      }
    },
  };

  addEventListener(name: string, fn: () => void): void {
    const list = this.listeners.get(name) || [];
    list.push(fn);
    this.listeners.set(name, list);
  }

  click(): void {
    for (const fn of this.listeners.get("click") || []) fn();
  }

  append(...nodes: FakeEl[]): void {
    for (const node of nodes) {
      node.parentNode = this;
      this.children.push(node);
    }
  }

  appendChild(node: FakeEl): FakeEl {
    node.parentNode = this;
    this.children.push(node);
    return node;
  }

  removeChild(node: FakeEl): FakeEl {
    const index = this.children.indexOf(node);
    if (index >= 0) {
      this.children.splice(index, 1);
    }
    node.parentNode = null;
    return node;
  }
}

type Sandbox = {
  document: {
    getElementById: (id: string) => FakeEl;
    createElement: () => FakeEl;
  };
  window: {
    addEventListener: (name: string, fn: (ev: { data?: unknown }) => void) => void;
  };
  acquireVsCodeApi: () => { postMessage: (v: unknown) => void };
};

function makeSandbox(): {
  sandbox: Sandbox;
  created: FakeEl[];
  getOrCreate: (id: string) => FakeEl;
  dispatch: (data: unknown) => void;
} {
  const created: FakeEl[] = [];
  const map = new Map<string, FakeEl>();
  const getOrCreate = (id: string) => {
    if (!map.has(id)) map.set(id, new FakeEl());
    return map.get(id)!;
  };
  const winListeners = new Map<string, (ev: { data?: unknown }) => void>();
  const sandbox: Sandbox = {
    document: {
      getElementById: (id: string) => getOrCreate(id),
      createElement: () => {
        const el = new FakeEl();
        created.push(el);
        return el;
      },
    },
    window: {
      addEventListener: (name, fn) => {
        winListeners.set(name, fn);
      },
    },
    acquireVsCodeApi: () => ({ postMessage: () => undefined }),
  };
  runInNewContext(extractWebviewScript(), sandbox);
  const dispatch = (data: unknown) => {
    const handler = winListeners.get("message");
    assert.ok(handler, "webview message handler must be registered");
    handler({ data });
  };
  return { sandbox, created, getOrCreate, dispatch };
}

test("Fix A: absolute changed-file path outside the workspace resolves as-is (never joined under the root)", () => {
  const desktopFile = "C:\\Users\\heman\\OneDrive\\Desktop\\desktop_health_check.py";
  const workspaceRoot = "C:\\some\\workspace";

  // Absolute paths must not be joined under the workspace root.
  assert.equal(
    normalizeChangedFilePath(desktopFile, workspaceRoot),
    path.normalize(desktopFile),
  );
  // Relative paths are resolved against the workspace root.
  assert.equal(
    normalizeChangedFilePath("src\\a.py", workspaceRoot),
    path.normalize("C:\\some\\workspace\\src\\a.py"),
  );
});

test("Fix A + B: a stale MISSING status upgrades to CREATED once the file exists on disk", () => {
  const desktopFile = "C:\\Users\\heman\\OneDrive\\Desktop\\desktop_health_check.py";
  const files = [{ path: desktopFile, status: "missing" }];
  let onDisk = false;

  const before = resolveChangedFileStatuses(files, "C:\\some\\workspace", () => onDisk);
  assert.equal(before.length, 1);
  assert.equal(before[0].path, path.normalize(desktopFile));
  assert.equal(before[0].status, "missing");

  // Staged acceptance wrote the file: the refresh must not keep MISSING.
  onDisk = true;
  const after = resolveChangedFileStatuses(files, "C:\\some\\workspace", () => onDisk);
  assert.equal(after.length, 1);
  assert.equal(after[0].status, "created");
  assert.equal(after[0].path, path.normalize(desktopFile));
});

test("Fix C: multiple file-card events in one turn produce exactly ONE deduped card (data level)", () => {
  const event1 = [{ path: "C:\\work\\a.py", status: "modified" }];
  const event2 = [
    { path: "C:/work/a.py", status: "modified" }, // same file, different separators
    { path: "C:\\work\\b.py", status: "created" },
  ];
  const merged = dedupeChangedFiles([...event1, ...event2], "C:\\work");
  const keys = merged.map((f) => f.path.toLowerCase());
  assert.equal(merged.length, 2, "one entry per unique path");
  assert.equal(new Set(keys).size, 2);
  if (process.platform === "win32") {
    assert.deepEqual(merged.map((f) => f.path), [
      path.normalize("C:\\work\\a.py"),
      path.normalize("C:\\work\\b.py"),
    ]);
  }
});

test("Fix C + B: two filesChanged events for one turn re-render exactly one card in place (webview script)", () => {
  const { getOrCreate, dispatch } = makeSandbox();
  const messages = getOrCreate("messages");
  const article = new FakeEl();
  article.className = "message assistant";
  messages.children.push(article);
  article.parentNode = messages;
  messages.lastElementChild = article;

  dispatch({
    type: "filesChanged",
    files: [{ path: "C:\\Users\\heman\\OneDrive\\Desktop\\desktop_health_check.py", status: "missing" }],
  });
  dispatch({
    type: "filesChanged",
    files: [
      { path: "C:\\Users\\heman\\OneDrive\\Desktop\\desktop_health_check.py", status: "created" },
      { path: "C:\\work\\b.py", status: "modified" },
    ],
  });

  const boxes = article.children.filter((c) => c.className === "changed-files-box");
  assert.equal(boxes.length, 1, "exactly one Files Changed card");
  const box = boxes[0];
  // Title + 2 rows after the second (superset) event.
  assert.equal(box.children.length, 3);
  const title = box.children[0];
  assert.equal(title.textContent, "Files Changed (2)");
  const statuses = box.children.slice(1).map((row) => row.children[0]?.children[0]?.textContent);
  assert.deepEqual(statuses, ["CREATED", "MODIFIED"]);
});

test("Glitch 2: consecutive duplicate prose lines collapse to one (pure function)", () => {
  assert.equal(
    collapseDuplicateProseLines(`${GLITCH_SENTENCE}\n${GLITCH_SENTENCE}`),
    GLITCH_SENTENCE,
  );
  // Duplicated paragraphs separated by a blank line collapse too.
  assert.equal(
    collapseDuplicateProseLines(`${GLITCH_SENTENCE}\n\n${GLITCH_SENTENCE}`),
    `${GLITCH_SENTENCE}\n`,
  );
  // Non-consecutive repeats are preserved.
  assert.equal(
    collapseDuplicateProseLines(`${GLITCH_SENTENCE}\nBetween.\n${GLITCH_SENTENCE}`),
    `${GLITCH_SENTENCE}\nBetween.\n${GLITCH_SENTENCE}`,
  );
  // Code fence contents are never collapsed.
  const fenced = "\`\`\`python\nprint(1)\nprint(1)\n\`\`\`";
  assert.equal(collapseDuplicateProseLines(fenced), fenced);
  // Indented (code-block) lines are never collapsed.
  const indented = "    print(1)\n    print(1)";
  assert.equal(collapseDuplicateProseLines(indented), indented);
});

test("Glitch 2: the embedded webview copy of collapseDuplicateProseLines behaves identically", () => {
  const script = extractWebviewScript();
  const startMarker = "/* __ORCHESTRATOR_PROSE_DEDUP_START__ */";
  const endMarker = "/* __ORCHESTRATOR_PROSE_DEDUP_END__ */";
  const start = script.indexOf(startMarker);
  const end = script.indexOf(endMarker);
  assert.ok(start >= 0 && end > start, "prose-dedup markers must exist in the webview script");
  const embedded = script.slice(start, end + endMarker.length);
  const sandbox: Record<string, unknown> = {};
  runInNewContext(embedded, sandbox);
  const embeddedFn = sandbox["collapseDuplicateProseLines"] as (t: string) => string;
  assert.equal(typeof embeddedFn, "function");
  assert.equal(
    embeddedFn(`${GLITCH_SENTENCE}\n\n${GLITCH_SENTENCE}`),
    `${GLITCH_SENTENCE}\n`,
  );
  const fenced = "\`\`\`\nprint(1)\nprint(1)\n\`\`\`";
  assert.equal(embeddedFn(fenced), fenced);
});

test("Glitch 2: a stream chunk duplicating the already-streamed tail is skipped", () => {
  const streamed = `Working.\n\n${GLITCH_SENTENCE}`;
  assert.equal(shouldSkipStreamChunk(streamed, GLITCH_SENTENCE), true);
  assert.equal(shouldSkipStreamChunk(streamed, ` ${GLITCH_SENTENCE} `), true);
  // A normal continuation chunk is never skipped.
  assert.equal(shouldSkipStreamChunk(streamed, "Next step:"), false);
  // A mid-word tail match is not treated as a duplicate.
  assert.equal(shouldSkipStreamChunk("banana", "na"), false);
  // Tiny/empty chunks are never skipped.
  assert.equal(shouldSkipStreamChunk(streamed, " "), false);
  assert.equal(shouldSkipStreamChunk(streamed, "a"), false);
});

test("Glitch 2 end-to-end (webview script): streamed duplicate is rendered once and streamEnd collapses the final payload", () => {
  const { created, dispatch } = makeSandbox();

  dispatch({ type: "streamStart" });
  dispatch({ type: "streamChunk", text: `${GLITCH_SENTENCE}\n\n` });
  // The final-text payload re-sends the sentence already streamed above the tool block.
  dispatch({ type: "streamChunk", text: GLITCH_SENTENCE });
  dispatch({
    type: "streamEnd",
    text: `${GLITCH_SENTENCE}\n\n${GLITCH_SENTENCE}\n\nDone.`,
    error: false,
  });

  const content = created.find((el) => el.className === "content markdown-body");
  assert.ok(content, "streaming content element must exist");
  const occurrences = content.innerHTML.split(GLITCH_SENTENCE).length - 1;
  assert.equal(occurrences, 1, "sentence must be rendered exactly once");
  assert.ok(content.innerHTML.includes("Done."));
});
