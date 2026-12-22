import assert from "node:assert/strict";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { createWebviewHtml } from "../src/webviewContent";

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
  readonly style: Record<string, string> = {};
  innerHTML = "";

  querySelectorAll(selector: string): FakeElement[] {
    if (selector === "button") {
      const result: FakeElement[] = [];
      const collect = (el: FakeElement) => {
        for (const child of el.children) {
          if (child.className.includes("btn") || child.className.includes("copy") || selector === "button") {
            result.push(child);
          }
          collect(child);
        }
      };
      collect(this);
      return result;
    }
    return [];
  }

  querySelector(selector: string): FakeElement | undefined {
    for (const child of this.children) {
      if (selector === ".tool-decision-note" && child.className === "tool-decision-note") {
        return child;
      }
      const found = child.querySelector(selector);
      if (found) return found;
    }
    return undefined;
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

  classList = {
    add: (cls: string) => {
      if (!this.className.includes(cls)) this.className += ` ${cls}`;
    },
    remove: (cls: string) => {
      this.className = this.className.replace(cls, "").trim();
    },
  };
}

function setupWebviewEnvironment() {
  const html = createWebviewHtml("vscode-webview-resource:", "test-nonce-123");
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)?.[1];
  assert.ok(script, "webview script is present");

  const elements = new Map(
    ["messages", "prompt", "send", "clear", "status", "output", "activity"]
      .map((id) => [id, new FakeElement()]),
  );
  const posted: Array<any> = [];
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
      postMessage: (value: any) => posted.push(value),
    }),
    document,
    window,
  });

  const onMessage = windowListeners.get("message");
  assert.ok(onMessage);

  return { elements, onMessage, posted };
}

/** The HTML of an element and everything below it. The answer is drawn in nested blocks. */
function htmlOf(el: FakeElement): string {
  return el.innerHTML + el.children.map(htmlOf).join("");
}

test("renders tool execution permission card and handles approve decision", () => {
  const { elements, onMessage, posted } = setupWebviewEnvironment();
  assert.equal(posted[0]?.type, "ready");

  onMessage({
    data: {
      type: "toolPrompt",
      id: "tool-req-1",
      command: "git reset --hard HEAD",
    },
  });

  const messages = elements.get("messages");
  assert.ok(messages);
  assert.equal(messages.children.length, 1);

  const card = messages.children[0];
  assert.equal(card.className, "message tool-card");
  assert.equal(card.dataset.toolPromptId, "tool-req-1");

  // Command is inside second child
  const cmdBox = card.children[1];
  assert.equal(cmdBox.className, "tool-command-box");
  assert.equal(cmdBox.children[0].textContent, "git reset --hard HEAD");

  // Actions are inside third child
  const actions = card.children[2];
  assert.equal(actions.className, "tool-actions");
  const approveBtn = actions.children[0];
  const rejectBtn = actions.children[1];
  assert.equal(approveBtn.textContent, "Approve");
  assert.equal(rejectBtn.textContent, "Reject");

  // Click Approve
  approveBtn.listeners.get("click")?.();

  // Webview should post toolDecision with approved: true
  const lastPost = posted[posted.length - 1];
  assert.equal(lastPost.type, "toolDecision");
  assert.equal(lastPost.id, "tool-req-1");
  assert.equal(lastPost.approved, true);

  // Buttons should be disabled and note displayed
  assert.equal(approveBtn.disabled, true);
  assert.equal(rejectBtn.disabled, true);
  const decisionNote = actions.children[2];
  assert.match(decisionNote.textContent, /Approved/);
});

test("renders tool execution permission card and handles reject decision", () => {
  const { elements, onMessage, posted } = setupWebviewEnvironment();

  onMessage({
    data: {
      type: "toolPrompt",
      id: "tool-req-2",
      command: "rm -rf node_modules",
    },
  });

  const messages = elements.get("messages");
  assert.ok(messages);
  const card = messages.children[0];
  const actions = card.children[2];
  const rejectBtn = actions.children[1];

  // Click Reject
  rejectBtn.listeners.get("click")?.();

  const lastPost = posted[posted.length - 1];
  assert.equal(lastPost.type, "toolDecision");
  assert.equal(lastPost.id, "tool-req-2");
  assert.equal(lastPost.approved, false);

  const decisionNote = actions.children[2];
  assert.match(decisionNote.textContent, /Rejected/);
});

test("streams assistant responses with markdown rendering and cursor", () => {
  const { elements, onMessage } = setupWebviewEnvironment();
  const messages = elements.get("messages");
  assert.ok(messages);

  onMessage({ data: { type: "streamStart" } });
  assert.equal(messages.children.length, 1);
  const streamingBubble = messages.children[0];
  assert.match(streamingBubble.className, /assistant/);
  assert.match(streamingBubble.className, /streaming/);

  onMessage({ data: { type: "streamChunk", text: "Here is your solution:\n```python\nprint('hello')\n```" } });
  // The activity card sits between the label and the answer.
  assert.match(streamingBubble.children[1].className, /activity-timeline/);
  const content = streamingBubble.children[2];
  assert.match(content.className, /markdown-body/);
  assert.match(htmlOf(content), /code-container/);
  assert.match(htmlOf(content), /python/);
  assert.match(htmlOf(content), /class="cursor"/);

  onMessage({ data: { type: "streamEnd", text: "Here is your solution:\n```python\nprint('hello')\n```", error: false } });
  assert.equal(streamingBubble.className.includes("streaming"), false);
  assert.match(htmlOf(content), /code-container/);
  assert.doesNotMatch(htmlOf(content), /class="cursor"/);
});
