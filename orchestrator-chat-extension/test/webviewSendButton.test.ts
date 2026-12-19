import assert from "node:assert/strict";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { createWebviewHtml } from "../src/webviewContent";

/**
 * Regression guard for the "send button does nothing" bug.
 *
 * The webview `<script>` is built inside a TypeScript template literal, so a
 * `\n` written in the source is emitted as a *real newline* into the rendered
 * JavaScript. That produced an unterminated string literal, which made the
 * whole script fail to parse - every listener was lost, so the send button and
 * Enter silently did nothing while the footer still read "Ready.".
 */

class FakeElement {
  className = "";
  textContent = "";
  value = "";
  disabled = false;
  open = false;
  scrollTop = 0;
  readonly scrollHeight = 32;
  readonly children: FakeElement[] = [];
  readonly listeners = new Map<string, (event?: any) => void>();
  readonly dataset: Record<string, string> = {};
  readonly style: Record<string, string> = {};
  innerHTML = "";

  querySelectorAll(): FakeElement[] {
    return [];
  }

  querySelector(): FakeElement | undefined {
    return undefined;
  }

  addEventListener(name: string, listener: (event?: any) => void): void {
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

  remove(): void {}

  classList = {
    add: (cls: string) => {
      if (!this.className.includes(cls)) this.className += ` ${cls}`;
    },
    remove: (cls: string) => {
      this.className = this.className.replace(cls, "").trim();
    },
    contains: (cls: string) => this.className.includes(cls),
    toggle: (cls: string) => {
      if (this.className.includes(cls)) {
        this.className = this.className.replace(cls, "").trim();
      } else {
        this.className += ` ${cls}`;
      }
    },
  };
}

interface WebviewSandbox {
  elements: Map<string, FakeElement>;
  posted: Array<any>;
  windowListeners: Map<string, (event: any) => void>;
}

function renderScript(): string {
  const html = createWebviewHtml("vscode-webview-resource:", "test-nonce-123");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script, "webview script is present");
  return script;
}

/**
 * Boots the rendered webview script with NO workspace context whatsoever:
 * no `workspaceFolders` (undefined), no VS Code workspace API at all.
 */
function setupNoWorkspaceWebview(): WebviewSandbox {
  const script = renderScript();
  const elements = new Map<string, FakeElement>(
    [
      "messages",
      "prompt",
      "send",
      "clear",
      "status",
      "output",
      "stop-btn",
      "attach-btn",
      "mic-btn",
      "history-btn",
      "new-chat-btn",
      "settings-btn",
      "export-md-btn",
      "session-search",
      "active-editor-pill",
      "primary-mode-trigger",
      "primary-mode-popover",
      "model-optimizer-trigger",
      "model-optimizer-popover",
      "exec-mode-trigger",
      "exec-mode-popover",
      "perm-mode-trigger",
      "exec-mode-label",
      "perm-mode-label",
      "model-optimizer-label",
    ].map((id) => [id, new FakeElement()]),
  );

  const posted: Array<any> = [];
  const windowListeners = new Map<string, (event: any) => void>();

  const document = {
    getElementById: (id: string) => elements.get(id) ?? null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => new FakeElement(),
    addEventListener: () => {},
    body: new FakeElement(),
  };

  const window = {
    addEventListener: (name: string, listener: (event: any) => void) => {
      windowListeners.set(name, listener);
    },
    removeEventListener: () => {},
  };

  runInNewContext(script, {
    acquireVsCodeApi: () => ({
      postMessage: (value: any) => posted.push(value),
      getState: () => undefined,
      setState: () => {},
    }),
    document,
    window,
    navigator: { clipboard: undefined },
    console,
    setTimeout,
    clearTimeout,
  });

  return { elements, posted, windowListeners };
}

function onlySendPayload(posted: Array<any>): any {
  const sends = posted.filter((message) => message && message.type === "send");
  assert.equal(sends.length, 1, "exactly one send message was posted");
  return sends[0];
}

test("rendered webview script parses without syntax errors", () => {
  const script = renderScript();
  assert.doesNotThrow(() => {
    new Function(script);
  }, "rendered webview script must parse cleanly");
});

test("send button click emits a valid payload with no workspace folder open", () => {
  const { elements, posted } = setupNoWorkspaceWebview();

  const prompt = elements.get("prompt")!;
  const send = elements.get("send")!;

  const clickHandler = send.listeners.get("click");
  assert.ok(clickHandler, "send button click handler is bound");

  prompt.value = "Create a Python file named downloads_check.py in my Downloads folder";
  clickHandler!();

  const payload = onlySendPayload(posted);
  assert.equal(
    payload.text,
    "Create a Python file named downloads_check.py in my Downloads folder",
  );
  assert.equal(typeof payload.chatMode, "string");
  assert.equal(typeof payload.executionMode, "string");
  assert.ok(Array.isArray(payload.attachedFiles), "attachedFiles is an array");
  assert.equal(prompt.value, "", "input is cleared after send");
});

test("Enter key emits a valid payload with no workspace folder open", () => {
  const { elements, posted } = setupNoWorkspaceWebview();

  const prompt = elements.get("prompt")!;
  const keydown = prompt.listeners.get("keydown");
  assert.ok(keydown, "prompt keydown handler is bound");

  prompt.value = "list my Downloads folder";
  let prevented = false;
  keydown!({
    key: "Enter",
    shiftKey: false,
    preventDefault: () => {
      prevented = true;
    },
  });

  assert.equal(prevented, true, "Enter default is prevented");
  const payload = onlySendPayload(posted);
  assert.equal(payload.text, "list my Downloads folder");
  assert.equal(prompt.value, "");
});

test("send is ignored for empty or whitespace-only input", () => {
  const { elements, posted } = setupNoWorkspaceWebview();

  const prompt = elements.get("prompt")!;
  const send = elements.get("send")!;

  prompt.value = "   ";
  send.listeners.get("click")!();

  const sends = posted.filter((message) => message && message.type === "send");
  assert.equal(sends.length, 0, "no send posted for empty input");
});

test("error boundary surfaces a visible notice in #output instead of failing silently", () => {
  const { elements, windowListeners } = setupNoWorkspaceWebview();

  const errorListener = windowListeners.get("error");
  assert.ok(errorListener, "window error listener is bound");

  errorListener!({
    message: "boom",
    error: new Error("boom from webview"),
  });

  const output = elements.get("output")!;
  assert.match(output.textContent, /UI Error/, "error is visible in #output");
  assert.match(output.textContent, /boom from webview/);
});
