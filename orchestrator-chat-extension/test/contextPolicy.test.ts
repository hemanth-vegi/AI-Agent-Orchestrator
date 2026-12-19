import assert from "node:assert/strict";
import { test } from "node:test";
import {
  createActiveEditorContext,
  isSensitiveContextFile,
  MAX_CONTEXT_FILE_CHARS,
} from "../src/contextPolicy";

test("sensitive credential and private-key paths are excluded", () => {
  for (const filePath of [
    "C:\\repo\\.env",
    "C:\\repo\\.env.local",
    "C:\\Users\\test\\.ssh\\id_ed25519",
    "C:\\repo\\service-private-key.json",
    "C:\\repo\\signing.pem",
    "C:\\repo\\app.pfx",
  ]) {
    assert.equal(isSensitiveContextFile(filePath), true, filePath);
  }
});

test("active editor context is redacted and bounded before transmission", () => {
  const context = createActiveEditorContext({
    name: "app.py",
    relativePath: "src/app.py",
    fsPath: "C:\\repo\\src\\app.py",
    selection: "2-4",
  }, 'api_key = "abcdefghijklmno"\n' + "x".repeat(MAX_CONTEXT_FILE_CHARS), "buffer");

  assert.ok(context);
  assert.equal(context.type, "active-editor-buffer");
  assert.match(context.content, /\[REDACTED\]/);
  assert.match(context.content, /truncated at 100 KB/);
  assert.ok(context.content.length <= MAX_CONTEXT_FILE_CHARS + 40);
});

test("sensitive active editor never produces context", () => {
  assert.equal(createActiveEditorContext({
    name: ".env",
    relativePath: ".env",
    fsPath: "C:\\repo\\.env",
  }, "API_KEY=should-not-leave", "buffer"), null);
});
