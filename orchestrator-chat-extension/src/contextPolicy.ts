import { redactSecrets } from "./chatBackend";

export const MAX_CONTEXT_FILE_CHARS = 100_000;

export type ActiveEditorContext = {
  name: string;
  relativePath: string;
  fsPath: string;
  selection?: string;
  content: string;
  type: "active-editor-selection" | "active-editor-buffer";
};

export function isSensitiveContextFile(filePath: string): boolean {
  const normalized = filePath.replace(/\\/g, "/").toLowerCase();
  const parts = normalized.split("/").filter(Boolean);
  const name = parts.at(-1) || "";
  const blockedDirectory = parts.some((part) =>
    [".ssh", ".aws", ".azure", ".gnupg", ".kube"].includes(part),
  );
  if (blockedDirectory) return true;
  if (/^\.env(?:$|\.)/.test(name)) return true;
  if ([".npmrc", ".pypirc", ".netrc", "credentials", "credentials.json"].includes(name)) return true;
  if (/^(?:id_(?:rsa|dsa|ecdsa|ed25519)|.*(?:private[-_]?key|credential|secret|access[-_]?token))/.test(name)) {
    return true;
  }
  return /\.(?:key|pem|p12|pfx|keystore)$/.test(name);
}

export function createActiveEditorContext(
  editor: Omit<ActiveEditorContext, "content" | "type">,
  content: string,
  kind: "selection" | "buffer",
): ActiveEditorContext | null {
  if (isSensitiveContextFile(editor.fsPath)) return null;
  const truncated = content.length > MAX_CONTEXT_FILE_CHARS;
  const safeContent = redactSecrets(content.slice(0, MAX_CONTEXT_FILE_CHARS));
  const boundedContent = truncated
    ? safeContent + "\n[Editor context truncated at 100 KB.]"
    : safeContent;
  return {
    ...editor,
    content: boundedContent || "[No text selected.]",
    type: kind === "buffer" ? "active-editor-buffer" : "active-editor-selection",
  };
}
