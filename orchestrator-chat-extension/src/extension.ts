import * as vscode from "vscode";
import * as path from "node:path";
import * as fs from "node:fs";
import { randomBytes } from "node:crypto";
import { spawnSync, type ChildProcess } from "node:child_process";
import {
  type ActiveModelEvent,
  type ActivityStep,
  type ApprovalRequest,
  type ChangedFile,
  ChatRunGate,
  classifyToolActionRisk,
  clearStagedReviewState,
  collapseDuplicateProseLines,
  type DerivedOrchestratorState,
  deriveOrchestratorState,
  type FailoverEvent,
  formatDisplayFilePath,
  loadEnabledModelsFromConfig,
  type ProviderErrorEvent,
  redactSecrets,
  resetOrchestratorRunState,
  resolveChangedFileStatuses,
  resolveOrchestratorScriptPath,
  runOrchestratorTask,
  type TokenUsageEvent,
  validateChatMessage,
} from "./chatBackend";
import {
  createActiveEditorContext,
  isSensitiveContextFile,
  MAX_CONTEXT_FILE_CHARS,
} from "./contextPolicy";
import {
  addFailoverStep,
  addProviderErrorStep,
  closeSteps,
  mergeActivityStep,
  routeLabel,
  stripToolMarkup,
  attachDraft,
  type TokenCount,
  TokenMeter,
  type TokenTotals,
} from "./liveTurn";
import { isProcessAlive, terminateChildProcessTree } from "./processControl";
import { PendingChangesManager } from "./pendingChangesManager";
import { createWebviewHtml } from "./webviewContent";

export function findOrchestratorScript(extensionRoot: string, configuredPath?: string): string {
  const folders = vscode.workspace.workspaceFolders?.map((f) => f.uri.fsPath);
  return resolveOrchestratorScriptPath(extensionRoot, configuredPath, folders);
}

export function cleanAssistantDisplayText(raw: string): string {
  if (!raw) {
    return "";
  }
  let text = stripToolMarkup(raw)
    .replace(/@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/gm, "")
    .replace(/^\s*(?:<<<<<<<|>>>>>>>)\s*END\s*$\r?\n?/gm, "")
    .replace(/^\s*>\s*📝\s*Staged[^\r\n]*$\r?\n?/gm, "")
    .replace(/^[^\r\n]*(?:API HTTP Error|API request failed|returned no assistant text)[^\r\n]*$\r?\n?/gm, "");

  // Deduplicate repeated ### FILE: <path> fenced blocks inside a single response
  const seen = new Set<string>();
  text = text.replace(
    /((?:^|\r?\n)\s*#{1,4}\s*FILE:\s*([^\r\n`*?<>|]+\.[a-zA-Z0-9_]{1,10})\s*\r?\n+```[^\r\n]*\r?\n[\s\S]*?```)/gi,
    (fullBlock, _block, rawPath) => {
      const normPath = String(rawPath || "").trim().replace(/\\/g, "/").toLowerCase();
      const normBody = fullBlock.replace(/\s+/g, " ").trim();
      const sig = `${normPath}::${normBody}`;
      if (seen.has(sig)) {
        return "";
      }
      seen.add(sig);
      return fullBlock;
    },
  );

  text = collapseDuplicateProseLines(text);
  return text.replace(/\n{3,}/g, "\n\n").trim();
}

/** The changed-files card shows applied patches as a diff, so the answer does not repeat them. */
export function withoutPatchBlocks(text: string): string {
  return text
    .replace(/(?:^|\n)[ \t]*#{1,4}[ \t]*(?:FILE:)?[^\r\n]*\r?\n+```[^\r\n]*\r?\n<<<<<<< SEARCH[\s\S]*?```/gi, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

type ChatMessage = {
  role: "user" | "assistant";
  text: string;
  error?: boolean;
  filesChanged?: ChangedFile[];
  activitySteps?: ActivityStep[];
  turn?: TurnSummary;
};

/** What the collapsed activity card shows once a turn has ended. */
type TurnSummary = {
  outcome: "completed" | "failed" | "stopped";
  durationMs: number;
  tokens: TokenCount;
};

/** The unfinished turn, kept so a reloaded webview can pick it up where it was. */
type LiveTurn = {
  startedAt: number;
  text: string;
  preview: string;
};

type AttachedFile = {
  name: string;
  relativePath: string;
  fsPath: string;
  content?: string;
  selection?: string;
  type?: string;
  data?: string;
};

type CapturedTerminalOutput = {
  execution: vscode.TerminalShellExecution;
  command: string;
  output: string;
  running: boolean;
  exitCode?: number;
};

const MAX_TERMINAL_OUTPUT_CHARS = 16_000;

interface ChatSession {
  id: string;
  title: string;
  createdAt: number;
  updatedAt: number;
  messages: ChatMessage[];
  tokenUsage?: TokenTotals;
}

type WebviewMessage =
  | { type: "ready" }
  | {
      type: "send";
      text: string;
      chatMode?: "agent" | "ask";
      executionMode?: "interactive" | "plan";
      workflow?: "agent" | "plan" | "ask";
      executionPolicy?: "ask_before_edits" | "auto_approve_safe";
      optimizeTier?: "standard" | "high" | "max";
      preferredAgent?: string;
      permissions?: "manual" | "auto" | "safe_auto";
      includeActiveEditor?: boolean;
      attachedFiles?: AttachedFile[];
    }
  | { type: "clear" }
  | { type: "stop" }
  | { type: "pickFiles" }
  | { type: "openSettings" }
  | { type: "openFile"; path: string }
  | { type: "openDiff"; path: string }
  | { type: "revealInExplorer"; path: string }
  | { type: "openStagedDiff"; path: string }
  | { type: "openTargetFolder" }
  | { type: "acceptFile"; path: string }
  | { type: "revertFile"; path: string }
  | { type: "getModels" }
  | { type: "ACCEPT_ALL" }
  | { type: "REJECT_ALL" }
  | { type: "approvalResponse"; requestId: string; choice: number | null }
  | { type: "toolDecision"; id: string; approved: boolean }
  | { type: "getSessions" }
  | { type: "switchSession"; sessionId: string }
  | { type: "newSession" }
  | { type: "requestRenameSession"; sessionId: string; currentTitle?: string }
  | { type: "renameSession"; sessionId: string; newTitle: string }
  | { type: "deleteSession"; sessionId: string }
  | { type: "exportMarkdown" }
  | { type: "insertAtCursor"; code: string }
  | { type: "applyToFile"; code: string; language?: string }
  | { type: "runInTerminal"; command: string }
  | { type: "toggleAutoApprove" }
  | { type: "setAutoApprove"; value: boolean }
  | { type: "resetState" };

function isWebviewMessage(value: unknown): value is WebviewMessage {
  if (typeof value !== "object" || value === null || !("type" in value)) {
    return false;
  }
  const msg = value as Record<string, unknown>;
  const simpleTypes = [
    "ready",
    "clear",
    "stop",
    "pickFiles",
    "openSettings",
    "openTargetFolder",
    "getSessions",
    "getModels",
    "newSession",
    "exportMarkdown",
    "ACCEPT_ALL",
    "REJECT_ALL",
    "toggleAutoApprove",
    "resetState",
  ];
  if (typeof msg.type === "string" && simpleTypes.includes(msg.type)) {
    return true;
  }
  if (msg.type === "setAutoApprove" && typeof msg.value === "boolean") {
    return true;
  }
  if (msg.type === "send" && typeof msg.text === "string") {
    if (msg.chatMode !== undefined && msg.chatMode !== "agent" && msg.chatMode !== "ask") return false;
    if (msg.executionMode !== undefined && msg.executionMode !== "interactive" && msg.executionMode !== "plan") return false;
    if (msg.workflow !== undefined && !["agent", "plan", "ask"].includes(String(msg.workflow))) return false;
    if (msg.executionPolicy !== undefined && !["ask_before_edits", "auto_approve_safe"].includes(String(msg.executionPolicy))) return false;
    if (msg.optimizeTier !== undefined && !["standard", "high", "max"].includes(String(msg.optimizeTier))) return false;
    if (msg.permissions !== undefined && !["manual", "auto", "safe_auto"].includes(String(msg.permissions))) return false;
    if (msg.includeActiveEditor !== undefined && typeof msg.includeActiveEditor !== "boolean") return false;
    if (msg.preferredAgent !== undefined && (typeof msg.preferredAgent !== "string" || msg.preferredAgent.length > 100)) return false;
    if (msg.attachedFiles !== undefined) {
      if (!Array.isArray(msg.attachedFiles) || msg.attachedFiles.length > 40) return false;
      if (!msg.attachedFiles.every((file) => {
        if (typeof file !== "object" || file === null) return false;
        const item = file as Record<string, unknown>;
        const carriesContext = (typeof item.content === "string" && item.content.length > 0 && item.content.length <= MAX_CONTEXT_FILE_CHARS + 80)
          || (typeof item.data === "string" && item.data.length > 0 && item.data.length <= 5_000_000);
        return typeof item.name === "string" && item.name.length <= 260
          && typeof item.relativePath === "string" && item.relativePath.length <= 2048
          && typeof item.fsPath === "string" && item.fsPath.length <= 4096
          && carriesContext;
      })) return false;
    }
    return true;
  }
  if (msg.type === "openFile" && typeof msg.path === "string") return true;
  if (msg.type === "openDiff" && typeof msg.path === "string") return true;
  if ((msg.type === "acceptFile" || msg.type === "revertFile") && typeof msg.path === "string") return true;
  if (msg.type === "revealInExplorer" && typeof msg.path === "string") return true;
  if (msg.type === "openStagedDiff" && typeof msg.path === "string") return true;
  if (msg.type === "switchSession" && typeof msg.sessionId === "string") return true;
  if (
    msg.type === "requestRenameSession" &&
    typeof msg.sessionId === "string" &&
    (msg.currentTitle === undefined || typeof msg.currentTitle === "string")
  ) {
    return true;
  }
  if (
    msg.type === "renameSession" &&
    typeof msg.sessionId === "string" &&
    typeof msg.newTitle === "string"
  ) {
    return true;
  }
  if (msg.type === "deleteSession" && typeof msg.sessionId === "string") return true;
  if (msg.type === "insertAtCursor" && typeof msg.code === "string") return true;
  if (msg.type === "applyToFile" && typeof msg.code === "string") return true;
  if (msg.type === "runInTerminal" && typeof msg.command === "string") return true;
  if (
    msg.type === "approvalResponse" &&
    typeof msg.requestId === "string" &&
    (msg.choice === null || (typeof msg.choice === "number" && Number.isInteger(msg.choice)))
  ) {
    return true;
  }
  return (
    msg.type === "toolDecision" &&
    typeof msg.id === "string" &&
    typeof msg.approved === "boolean"
  );
}

class OrchestratorChatView implements vscode.WebviewViewProvider {
  public readonly pendingChanges = new PendingChangesManager();
  public onRunStateChange?: () => void;
  /** Called with the files the user decided on, once none is waiting any more. */
  public onReviewResolved?: (files: string[]) => void;
  private readonly reviewedFiles = new Set<string>();
  public getBeforeContent(filePath: string): string {
    const resolved = path.resolve(filePath);
    const snap = this.pendingChanges.getSnapshot(resolved);
    if (snap) {
      return snap.content ?? "";
    }
    const gitContent = this.readGitHeadContent(resolved);
    if (gitContent !== undefined) {
      return gitContent;
    }
    return "";
  }
  public pushOrchestratorState(derived: DerivedOrchestratorState): void {
    this.latestDerivedState = derived;
    this.currentStatus = derived.footerText;
    this.post({ type: "orchestratorState", state: derived });
  }
  public isBusy(): boolean {
    return this.busy;
  }
  public resetInternalState(): void {
    this.busy = false;
    this.runGate.forceReset();
    if (this.activeProcess && this.activeProcess.exitCode === null) {
      terminateChildProcessTree(this.activeProcess);
      this.activeProcess = undefined;
    }
    this.stopRequested = false;
    this.activeTurnPermissions = undefined;
    this.activeModelInfo = undefined;
    this.finishPendingApproval(null);
    this.finishPendingToolPrompt(false);
    this.post({ type: "busy", value: false });
    this.setStatus("Ready.");
    this.onRunStateChange?.();
  }
  private view?: vscode.WebviewView;
  private readonly messages: ChatMessage[] = [];
  private readonly runGate = new ChatRunGate();
  private busy = false;
  private output = "";
  private currentStatus = "Ready.";
  private latestDerivedState?: DerivedOrchestratorState;
  private nextApprovalId = 0;
  private activeProcess?: ChildProcess;
  private activeSessionId?: string;
  private activeEditorInfo: AttachedFile | null = null;
  private stopRequested = false;
  private lastChangedFiles: ChangedFile[] = [];
  private currentActivitySteps: ActivityStep[] = [];
  private activeWorkspaceRoot?: string;
  private activeTurnPermissions?: "manual" | "safe_auto";
  private activeModelInfo?: ActiveModelEvent;
  private readonly tokenMeter = new TokenMeter();
  private liveTurn?: LiveTurn;
  private readonly terminalOutput = new Map<vscode.Terminal, CapturedTerminalOutput>();
  private pendingApproval?: {
    requestId: string;
    request: ApprovalRequest;
    resolve: (choice: number | null) => void;
  };
  private pendingToolPrompt?: {
    id: string;
    command: string;
    reason?: string;
    outsideWorkspace: boolean;
    resolve: (approved: boolean) => void;
  };

  constructor(
    private readonly extensionRoot: vscode.Uri,
    private readonly context?: vscode.ExtensionContext,
  ) {
    context?.subscriptions.push(vscode.window.onDidCloseTerminal((terminal) => {
      this.terminalOutput.delete(terminal);
    }));
    const onTerminalExecutionEnd = vscode.window.onDidEndTerminalShellExecution;
    if (typeof onTerminalExecutionEnd === "function") {
      context?.subscriptions.push(onTerminalExecutionEnd((event) => {
        const capture = this.terminalOutput.get(event.terminal);
        if (capture?.execution !== event.execution) return;
        capture.exitCode = event.exitCode;
        capture.running = false;
      }));
    }
  }

  resolveWebviewView(view: vscode.WebviewView): void {
    this.view = view;
    view.webview.options = { enableScripts: true };
    view.webview.html = createWebviewHtml(view.webview.cspSource, getNonce());
    view.webview.onDidReceiveMessage((value: unknown) => {
      if (!isWebviewMessage(value)) {
        return;
      }
      const message = value;
      if (message.type === "ready") {
        this.postRestore();
        this.postWorkspaceInfo();
        this.postAvailableModels();
        this.updateActiveEditor();
        this.postSessionsList();
        this.onRunStateChange?.();
        if (this.pendingChanges.hasStagedChanges()) {
          this.post({
            type: "SHOW_DIFF_REVIEW",
            summary: this.pendingChanges.getSummary(),
          });
        }
      } else if (message.type === "clear") {
        if (!this.busy) {
          void this.createNewSession();
        }
      } else if (message.type === "send") {
        void this.submit(message);
      } else if (message.type === "stop") {
        this.stopCurrentRun();
      } else if (message.type === "pickFiles") {
        void this.handlePickFiles();
      } else if (message.type === "openSettings") {
        void vscode.commands.executeCommand("workbench.action.openSettings", "@ext:local.orchestrator-chat");
      } else if (message.type === "openFile") {
        void this.handleOpenFile(message.path);
      } else if (message.type === "openDiff") {
        void this.handleOpenDiff(message.path);
      } else if (message.type === "revealInExplorer") {
        void this.handleRevealInExplorer(message.path);
      } else if (message.type === "openTargetFolder") {
        const info = this.resolveWorkspaceTarget();
        if (info.targetPath) {
          void this.handleRevealInExplorer(info.targetPath);
        }
      } else if (message.type === "openStagedDiff") {
        void this.handleOpenStagedDiff(message.path);
      } else if (message.type === "acceptFile") {
        void this.handleAcceptFile(message.path);
      } else if (message.type === "revertFile") {
        void this.handleRevertFile(message.path);
      } else if (message.type === "getModels") {
        this.postAvailableModels();
      } else if (message.type === "ACCEPT_ALL") {
        void this.handleAcceptAllStagedChanges();
      } else if (message.type === "REJECT_ALL") {
        this.handleRejectAllStagedChanges();
      } else if (message.type === "approvalResponse") {
        this.resolveApproval(message.requestId, message.choice);
      } else if (message.type === "toolDecision") {
        this.resolveToolDecision(message.id, message.approved);
      } else if (message.type === "getSessions") {
        this.postSessionsList();
      } else if (message.type === "switchSession") {
        void this.switchSession(message.sessionId);
      } else if (message.type === "newSession") {
        if (!this.busy) {
          void this.createNewSession();
        }
      } else if (message.type === "requestRenameSession") {
        void this.promptRenameSession(message.sessionId, message.currentTitle);
      } else if (message.type === "renameSession") {
        void this.renameSession(message.sessionId, message.newTitle);
      } else if (message.type === "deleteSession") {
        void this.deleteSession(message.sessionId);
      } else if (message.type === "exportMarkdown") {
        void this.exportMarkdown();
      } else if (message.type === "insertAtCursor") {
        void this.handleInsertAtCursor(message.code);
      } else if (message.type === "applyToFile") {
        void this.handleApplyToFile(message.code, message.language);
      } else if (message.type === "runInTerminal") {
        void this.handleRunInTerminal(message.command);
      } else if (message.type === "toggleAutoApprove") {
        const config = vscode.workspace.getConfiguration("orchestratorChat");
        const current = config.get<boolean>("autoApprove", true);
        void config.update("autoApprove", !current, vscode.ConfigurationTarget.Global);
        this.post({ type: "autoApproveChanged", value: !current });
      } else if (message.type === "setAutoApprove") {
        const config = vscode.workspace.getConfiguration("orchestratorChat");
        void config.update("autoApprove", message.value, vscode.ConfigurationTarget.Global);
        this.post({ type: "autoApproveChanged", value: message.value });
      } else if (message.type === "resetState") {
        void vscode.commands.executeCommand("orchestratorChat.resetState");
      }
    });

    view.onDidDispose(() => {
      this.view = undefined;
      this.finishPendingApproval(null);
      this.finishPendingToolPrompt(false);
      this.stopCurrentRun();
    });

    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration("orchestratorChat.autoApprove")) {
        const autoApprove = vscode.workspace.getConfiguration("orchestratorChat").get<boolean>("autoApprove", true);
        this.post({ type: "autoApproveChanged", value: autoApprove });
      }
      if (e.affectsConfiguration("orchestratorChat.projectPath")) {
        this.postWorkspaceInfo();
      }
      if (e.affectsConfiguration("orchestratorChat.orchestratorPath")) {
        this.postAvailableModels();
      }
    });

    if (typeof vscode.workspace.onDidChangeWorkspaceFolders === "function") {
      vscode.workspace.onDidChangeWorkspaceFolders(() => {
        this.postWorkspaceInfo();
      });
    }

    vscode.window.onDidChangeActiveTextEditor(() => {
      this.updateActiveEditor();
      this.postWorkspaceInfo();
    });
    vscode.window.onDidChangeTextEditorSelection(() => this.updateActiveEditor());
    vscode.workspace.onDidChangeTextDocument((e) => {
      if (vscode.window.activeTextEditor?.document === e.document) {
        this.updateActiveEditor();
      }
    });
  }

  public updateActiveEditor(): void {
    const editor = vscode.window.activeTextEditor;
    if (editor && editor.document) {
      const isFile = editor.document.uri.scheme === "file";
      const isUntitled = editor.document.uri.scheme === "untitled";
      if (isFile || isUntitled) {
        const fsPath = editor.document.fileName;
        const name = isUntitled ? (path.basename(fsPath) || "Untitled-1") : path.basename(fsPath);
        const relativePath = isFile ? vscode.workspace.asRelativePath(editor.document.uri) : name;
        const selection = editor.selection;
        const selectionRange = !selection.isEmpty
            ? String(selection.start.line + 1) + "-" + String(selection.end.line + 1)
          : undefined;
          if (isSensitiveContextFile(fsPath)) {
            this.activeEditorInfo = null;
          } else {
            const selectedText = !selection.isEmpty
              ? editor.document.getText(selection).slice(0, MAX_CONTEXT_FILE_CHARS)
              : undefined;
            const safeSelection = selectedText === undefined
              ? undefined
              : createActiveEditorContext({
                  name,
                  relativePath,
                  fsPath,
                  selection: selectionRange,
                }, selectedText, "selection")?.content;
            this.activeEditorInfo = {
              name,
              relativePath,
              fsPath,
              selection: selectionRange,
              content: safeSelection,
            };
          }
      } else {
        this.activeEditorInfo = null;
      }
    } else {
      this.activeEditorInfo = null;
    }
    this.post({ type: "activeEditor", editor: this.activeEditorInfo });
  }

  /** Sends the whole visible state, including an unfinished turn. */
  private postRestore(): void {
    const derived = this.latestDerivedState ?? deriveOrchestratorState(null, { isBusy: this.busy });
    this.currentStatus = derived.footerText;
    this.post({
      type: "restore",
      messages: this.messages.map((message) => ({
        ...message,
        filesChanged: message.filesChanged?.map((file) => this.withCurrentReview(file)),
      })),
      output: redactSecrets(this.output),
      status: derived.footerText,
      orchestratorState: derived,
      busy: this.busy,
      autoApprove: vscode.workspace.getConfiguration("orchestratorChat").get<boolean>("autoApprove", true),
      activeModel: this.activeModelInfo,
      tokenUsage: this.tokenMeter.snapshot(),
      live: this.liveTurn && { ...this.liveTurn, steps: this.currentActivitySteps },
      approval: this.pendingApproval && {
        requestId: this.pendingApproval.requestId,
        request: this.pendingApproval.request,
      },
      toolPrompt: this.pendingToolPrompt && {
        id: this.pendingToolPrompt.id,
        command: redactSecrets(this.pendingToolPrompt.command),
        reason: this.pendingToolPrompt.reason,
        outsideWorkspace: this.pendingToolPrompt.outsideWorkspace,
      },
    });
  }

  private postTokenUsage(): void {
    this.post({ type: "tokenUsage", totals: this.tokenMeter.snapshot() });
  }

  private getSessions(): ChatSession[] {
    return this.context?.workspaceState.get<ChatSession[]>("orchestratorChat.sessions", []) || [];
  }

  private async saveSessions(sessions: ChatSession[]): Promise<void> {
    await this.context?.workspaceState.update("orchestratorChat.sessions", sessions);
  }

  private postSessionsList(): void {
    const sessions = this.getSessions().map((s) => ({
      id: s.id,
      title: s.title,
      createdAt: s.createdAt,
      updatedAt: s.updatedAt,
      messageCount: s.messages.length,
    }));
    this.post({
      type: "sessionsList",
      sessions,
      activeSessionId: this.activeSessionId,
    });
  }

  private async ensureActiveSession(firstPrompt: string): Promise<string> {
    let sessions = this.getSessions();
    if (this.activeSessionId) {
      const existing = sessions.find((s) => s.id === this.activeSessionId);
      if (existing) {
        existing.updatedAt = Date.now();
        existing.messages = [...this.messages];
        existing.tokenUsage = this.tokenMeter.snapshot();
        await this.saveSessions(sessions);
        this.postSessionsList();
        return existing.id;
      }
    }
    const id = `session-${Date.now()}`;
    const cleanTitle = firstPrompt.trim().replace(/\r?\n/g, " ").slice(0, 32) || "New Chat";
    const newSession: ChatSession = {
      id,
      title: cleanTitle,
      createdAt: Date.now(),
      updatedAt: Date.now(),
      messages: [...this.messages],
      tokenUsage: this.tokenMeter.snapshot(),
    };
    sessions.unshift(newSession);
    if (sessions.length > 50) sessions = sessions.slice(0, 50);
    this.activeSessionId = id;
    await this.saveSessions(sessions);
    this.postSessionsList();
    return id;
  }

  private async switchSession(sessionId: string): Promise<void> {
    if (this.busy) return;
    const sessions = this.getSessions();
    const target = sessions.find((s) => s.id === sessionId);
    if (target) {
      this.activeSessionId = target.id;
      this.messages.length = 0;
      this.messages.push(...target.messages);
      this.output = "";
      this.lastChangedFiles = [];
      this.currentActivitySteps = [];
      this.activeModelInfo = undefined;
      this.tokenMeter.load(target.tokenUsage);
      this.postRestore();
      this.postSessionsList();
    }
  }

  private postAvailableModels(): void {
    const configuredScript = vscode.workspace.getConfiguration("orchestratorChat")
      .get<string>("orchestratorPath", "").trim();
    const orchestratorScript = findOrchestratorScript(this.extensionRoot.fsPath, configuredScript);
    const models = loadEnabledModelsFromConfig(orchestratorScript);
    this.post({ type: "availableModels", models });
  }

  private async createNewSession(): Promise<void> {
    if (this.busy) return;
    this.pendingChanges.discardAll();
    this.post({ type: "HIDE_DIFF_REVIEW", action: "rejected", count: 0 });
    this.activeSessionId = undefined;
    this.messages.length = 0;
    this.output = "";
    this.lastChangedFiles = [];
    this.currentActivitySteps = [];
    this.activeModelInfo = undefined;
    this.tokenMeter.load();
    this.postRestore();
    this.postSessionsList();
  }

  private async promptRenameSession(sessionId: string, currentTitle?: string): Promise<void> {
    const sessions = this.getSessions();
    const target = sessions.find((s) => s.id === sessionId);
    const initial = currentTitle ?? target?.title ?? "";
    const newTitle = await vscode.window.showInputBox({
      prompt: "Enter new session name",
      value: initial,
      validateInput: (value) => (value.trim() ? undefined : "Session name cannot be empty"),
    });
    if (newTitle && newTitle.trim()) {
      await this.renameSession(sessionId, newTitle.trim());
    }
  }

  private async renameSession(sessionId: string, newTitle: string): Promise<void> {
    const sessions = this.getSessions();
    const target = sessions.find((s) => s.id === sessionId);
    if (target && newTitle.trim()) {
      target.title = newTitle.trim();
      target.updatedAt = Date.now();
      await this.saveSessions(sessions);
      this.postSessionsList();
    }
  }

  private async deleteSession(sessionId: string): Promise<void> {
    if (this.busy && this.activeSessionId === sessionId) {
      this.setStatus("Stop the current run before deleting its chat.");
      return;
    }
    let sessions = this.getSessions();
    sessions = sessions.filter((s) => s.id !== sessionId);
    await this.saveSessions(sessions);

    if (this.activeSessionId === sessionId) {
      await this.createNewSession();
    } else {
      this.postSessionsList();
    }
  }

  private async exportMarkdown(): Promise<void> {
    if (this.messages.length === 0) {
      vscode.window.showInformationMessage("No messages to export.");
      return;
    }
    const session = this.activeSessionId
      ? this.getSessions().find((s) => s.id === this.activeSessionId)
      : undefined;
    const title = session?.title || "Orchestrator Chat Export";
    let md = `# ${title}\n\n*Exported on ${new Date().toLocaleString()}*\n\n---\n\n`;
    for (const m of this.messages) {
      const header = m.role === "user" ? "### 👤 User" : "### 🤖 Orchestrator Agent";
      md += `${header}\n\n${m.text}\n\n`;
      if (m.filesChanged && m.filesChanged.length > 0) {
        md += "**Changed files:**\n";
        for (const f of m.filesChanged) {
          md += `- \`${f.path}\` (${f.status})\n`;
        }
        md += "\n";
      }
    }
    const doc = await vscode.workspace.openTextDocument({
      content: md,
      language: "markdown",
    });
    await vscode.window.showTextDocument(doc);
  }

  private async handleInsertAtCursor(code: string): Promise<void> {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      vscode.window.showErrorMessage("No active editor to insert code into.");
      return;
    }
    await editor.edit((editBuilder) => {
      editBuilder.replace(editor.selection, code);
    });
    vscode.window.showInformationMessage("Code inserted at cursor.");
  }

  private async handleApplyToFile(code: string, language?: string): Promise<void> {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      const choice = await vscode.window.showQuickPick(["Open as Unsaved Document", "Save as New File…"], {
        placeHolder: "No text editor is active. Choose where to put the agent code.",
      });
      if (choice === "Open as Unsaved Document") {
        const doc = await vscode.workspace.openTextDocument({ content: code, language: language || "plaintext" });
        await vscode.window.showTextDocument(doc);
      } else if (choice === "Save as New File…") {
        await this.saveAgentCodeAsNewFile(code);
      }
      return;
    }

    const doc = editor.document;
    const hasSelection = !editor.selection.isEmpty;
    const selectionAction = "Replace Selection";
    const replaceAction = "Replace Entire Buffer";
    const openAction = "Open as Unsaved Document";
    const saveAction = "Save as New File…";
    const actions = [
      ...(hasSelection ? [selectionAction] : []),
      replaceAction,
      openAction,
      saveAction,
    ];
    const choice = await vscode.window.showQuickPick(actions, {
      placeHolder: `Apply agent code to ${path.basename(doc.fileName) || "the active document"}. Choose the text to replace.`,
    });

    if (choice === openAction) {
      const newDoc = await vscode.workspace.openTextDocument({
        content: code,
        language: doc.languageId || language || "plaintext",
      });
      await vscode.window.showTextDocument(newDoc);
      return;
    }
    if (choice === saveAction) {
      await this.saveAgentCodeAsNewFile(code);
      return;
    }
    if (choice !== selectionAction && choice !== replaceAction) return;

    const beforeText = doc.getText();
    const beforeDoc = await vscode.workspace.openTextDocument({
      content: beforeText,
      language: doc.languageId || language || "plaintext",
    });
    const targetRange = choice === selectionAction
      ? editor.selection
      : new vscode.Range(doc.positionAt(0), doc.positionAt(beforeText.length));

    let applied = false;
    try {
      applied = await editor.edit((editBuilder) => editBuilder.replace(targetRange, code));
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      await vscode.window.showErrorMessage(`Could not apply agent code: ${detail}`);
      return;
    }
    if (!applied) {
      await vscode.window.showErrorMessage("VS Code did not apply the edit. The document was left unchanged.");
      return;
    }

    const isUntitled = doc.isUntitled || doc.uri.scheme === "untitled";
    vscode.window.showInformationMessage(`Agent code applied to ${path.basename(doc.fileName) || "Untitled document"}.`);

    if (!isUntitled || beforeText.trim().length > 0) {
      try {
        await vscode.commands.executeCommand(
          "vscode.diff",
          beforeDoc.uri,
          doc.uri,
          `${path.basename(doc.fileName) || "Untitled"} (Before vs Applied Agent Code)`,
        );
      } catch (error) {
        // Suppress failure to open diff on untitled documents
      }
    }
  }

  private async saveAgentCodeAsNewFile(code: string): Promise<void> {
    const uri = await vscode.window.showSaveDialog({ saveLabel: "Save Agent Code" });
    if (!uri) return;
    try {
      await vscode.workspace.fs.writeFile(uri, Buffer.from(code, "utf8"));
      const doc = await vscode.workspace.openTextDocument(uri);
      await vscode.window.showTextDocument(doc);
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      await vscode.window.showErrorMessage(`Could not save agent code: ${detail}`);
    }
  }

  private async handleRunInTerminal(command: string): Promise<void> {
    const runAction = "Run in Terminal";
    const choice = await vscode.window.showQuickPick([
      { label: runAction, detail: command },
      { label: "Cancel" },
    ], { placeHolder: "Run this command in the terminal?" });
    if (choice?.label !== runAction) return;
    const terminal = vscode.window.activeTerminal || vscode.window.createTerminal("Orchestrator");
    terminal.show();
    const shellIntegration = await this.waitForTerminalShellIntegration(terminal, 3000);
    if (shellIntegration) {
      try {
        const execution = shellIntegration.executeCommand(command);
        this.captureTerminalExecution(terminal, command, execution);
        return;
      } catch {
        // Some terminal types expose shell integration but cannot execute through it.
      }
    }
    terminal.sendText(command);
    this.post({
      type: "status",
      text: "Command sent to the terminal. VS Code shell integration is unavailable, so its output cannot be attached with @terminal.",
    });
  }

  private async waitForTerminalShellIntegration(
    terminal: vscode.Terminal,
    timeoutMs: number,
  ): Promise<vscode.TerminalShellIntegration | undefined> {
    if (terminal.shellIntegration) return terminal.shellIntegration;
    const onChange = vscode.window.onDidChangeTerminalShellIntegration;
    if (typeof onChange !== "function") return undefined;

    return new Promise((resolve) => {
      let timer: ReturnType<typeof setTimeout>;
      const subscription = onChange((event) => {
        if (event.terminal !== terminal) return;
        clearTimeout(timer);
        subscription.dispose();
        resolve(event.shellIntegration);
      });
      timer = setTimeout(() => {
        subscription.dispose();
        resolve(terminal.shellIntegration);
      }, timeoutMs);
    });
  }

  private captureTerminalExecution(
    terminal: vscode.Terminal,
    command: string,
    execution: vscode.TerminalShellExecution,
  ): void {
    const capture: CapturedTerminalOutput = {
      execution,
      command: redactSecrets(command).slice(0, 1000),
      output: "",
      running: true,
    };
    this.terminalOutput.set(terminal, capture);
    void (async () => {
      try {
        for await (const chunk of execution.read()) {
          capture.output = (capture.output + chunk).slice(-MAX_TERMINAL_OUTPUT_CHARS);
        }
      } catch {
        // Keep any output already received; shell integration may end before the stream closes.
      } finally {
        if (this.terminalOutput.get(terminal) === capture) capture.running = false;
      }
    })();
  }

  private async handlePickFiles(): Promise<void> {
    const actions = [
      { label: "Attach workspace files", description: "Choose files already in this workspace", id: "workspace" },
      { label: "Attach files from anywhere…", description: "Use the native file picker", id: "files" },
      { label: "Attach a folder as read-only context…", description: "Read a bounded file sample from the selected folder", id: "folder" },
      { label: "Open a file in VS Code…", description: "Open a file in an editor tab", id: "openFile" },
      { label: "Open a folder as a workspace…", description: "Choose whether to open in a new or current window", id: "openFolder" },
    ];
    const action = await vscode.window.showQuickPick(actions, {
      placeHolder: "Attach context or open a file or folder",
    });
    if (!action) return;
    if (action.id === "files") return this.handleExternalFileAttach();
    if (action.id === "folder") return this.handleFolderAttach();
    if (action.id === "openFile") return this.openFileDialog();
    if (action.id === "openFolder") return this.openFolderAsWorkspace();

    const items: vscode.QuickPickItem[] = [];
    const currentEditor = vscode.window.activeTextEditor;
    if (currentEditor && currentEditor.document.uri.scheme === "file") {
      items.push({
        label: `$(file) ${path.basename(currentEditor.document.fileName)}`,
        description: "Active Editor",
        detail: vscode.workspace.asRelativePath(currentEditor.document.uri),
      });
    }

    for (const doc of vscode.workspace.textDocuments) {
      if (doc.uri.scheme === "file" && doc !== currentEditor?.document) {
        const rel = vscode.workspace.asRelativePath(doc.uri);
        if (!items.some((i) => i.detail === rel)) {
          items.push({
            label: `$(file) ${path.basename(doc.fileName)}`,
            description: "Open Tab",
            detail: rel,
          });
        }
      }
    }

    try {
      const found = await vscode.workspace.findFiles("**/*", "**/node_modules/**", 50);
      for (const uri of found) {
        const rel = vscode.workspace.asRelativePath(uri);
        if (!items.some((i) => i.detail === rel)) {
          items.push({
            label: `$(file) ${path.basename(uri.fsPath)}`,
            description: "Workspace",
            detail: rel,
          });
        }
      }
    } catch {
      // workspace search failed or single file open
    }

    const selected = await vscode.window.showQuickPick(items, {
      canPickMany: true,
      placeHolder: "Select workspace files or tabs to attach as context for Orchestrator",
    });

    if (selected && selected.length > 0) {
      const attached: AttachedFile[] = [];
      const workspaceFolder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "";
      for (const item of selected) {
        if (!item.detail) continue;
        const fullPath = path.isAbsolute(item.detail)
          ? item.detail
          : path.resolve(workspaceFolder, item.detail);
        const attachment = await this.readContextFile(fullPath, item.detail, "workspace");
        if (attachment) attached.push(attachment);
      }
      if (attached.length > 0) this.post({ type: "filesAttached", files: attached });
    }
  }

  private async handleExternalFileAttach(): Promise<void> {
    const selected = await vscode.window.showOpenDialog({
      canSelectFiles: true,
      canSelectFolders: false,
      canSelectMany: true,
      openLabel: "Attach Files",
      filters: {
        "Code and text": ["py", "js", "jsx", "ts", "tsx", "json", "yaml", "yml", "md", "txt", "html", "css", "xml", "toml", "ini", "sql", "sh", "ps1", "cs", "java", "go", "rs", "c", "cpp", "h", "log", "csv"],
        Images: ["png", "jpg", "jpeg", "gif", "webp", "bmp"],
        "All files": ["*"],
      },
    });
    if (!selected?.length) return;

    const roots = vscode.workspace.workspaceFolders?.map((folder) => folder.uri.fsPath) || [];
    const attached: AttachedFile[] = [];
    let skippedSensitive = false;
    for (const uri of selected) {
      const fullPath = uri.fsPath;
      const relative = this.workspaceRelativePath(fullPath, roots);
      if (isSensitiveContextFile(fullPath)) {
        skippedSensitive = true;
        continue;
      }
      const attachment = await this.readContextFile(fullPath, relative, relative.startsWith("external:") ? "external" : "workspace");
      if (attachment) attached.push(attachment);
    }
    if (attached.length > 0) this.post({ type: "filesAttached", files: attached });
    if (skippedSensitive) {
      void vscode.window.showWarningMessage(
        "Potential credential files were not attached. Secret-like values in other selected text files are redacted.",
      );
    }
  }

  private async handleFolderAttach(): Promise<void> {
    const selected = await vscode.window.showOpenDialog({
      canSelectFiles: false,
      canSelectFolders: true,
      canSelectMany: false,
      openLabel: "Attach Folder as Read-Only Context",
    });
    if (!selected?.length) return;
    const folderPath = selected[0].fsPath;
    const folderName = path.basename(folderPath) || folderPath;
    const content = await this.readFolderContext(folderPath);
    this.post({
      type: "filesAttached",
      files: [{
        name: `${folderName} (folder context)`,
        relativePath: `external-folder:${folderPath}`,
        fsPath: folderPath,
        content,
        type: "folder",
      }],
    });
  }

  private workspaceRelativePath(fullPath: string, roots: string[]): string {
    for (const root of roots) {
      const relative = path.relative(root, fullPath);
      if (relative === "" || (!relative.startsWith(`..${path.sep}`) && relative !== ".." && !path.isAbsolute(relative))) {
        return relative || path.basename(fullPath);
      }
    }
    return `external:${fullPath}`;
  }

  private async readContextFile(fullPath: string, relativePath: string, source: "workspace" | "external"): Promise<AttachedFile | null> {
    try {
      if (isSensitiveContextFile(fullPath)) return null;
      const stat = await fs.promises.stat(fullPath);
      if (!stat.isFile()) return null;
      const name = path.basename(fullPath);
      const imageMimes: Record<string, string> = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
      };
      const extension = path.extname(fullPath).toLowerCase();
      if (imageMimes[extension]) {
        if (stat.size > 3_500_000) return null;
        const buffer = await fs.promises.readFile(fullPath);
        return {
          name,
          relativePath,
          fsPath: fullPath,
          type: source === "external" ? "external-image" : "image",
          data: `data:${imageMimes[extension]};base64,${buffer.toString("base64")}`,
        };
      }
      if (stat.size > 2_000_000) return null;
      const buffer = await fs.promises.readFile(fullPath);
      if (buffer.includes(0)) return null;
      const decoded = new TextDecoder("utf-8", { fatal: true }).decode(buffer);
      const truncated = decoded.length > MAX_CONTEXT_FILE_CHARS;
      const text = redactSecrets(decoded.slice(0, MAX_CONTEXT_FILE_CHARS));
      return {
        name,
        relativePath,
        fsPath: fullPath,
        content: truncated ? text + "\n[Attachment truncated at 100 KB.]" : (text || "[Empty file.]"),
        type: source,
      };
    } catch {
      return null;
    }
  }

  private async readFolderContext(folderPath: string): Promise<string> {
    const excluded = new Set([".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist"]);
    const pending = [folderPath];
    const blocks: string[] = [];
    let totalChars = 0;
    let visitedFiles = 0;
    while (pending.length > 0 && visitedFiles < 40 && totalChars < 95_000) {
      const current = pending.shift()!;
      let entries: fs.Dirent[];
      try {
        entries = await fs.promises.readdir(current, { withFileTypes: true });
      } catch {
        continue;
      }
      entries.sort((a, b) => a.name.localeCompare(b.name));
      for (const entry of entries) {
        if (excluded.has(entry.name) || entry.isSymbolicLink()) continue;
        const fullPath = path.join(current, entry.name);
        if (entry.isDirectory()) {
          pending.push(fullPath);
          continue;
        }
        if (!entry.isFile() || isSensitiveContextFile(fullPath)) continue;
        visitedFiles += 1;
        const relative = path.relative(folderPath, fullPath);
        const attachment = await this.readContextFile(fullPath, relative, "workspace");
        if (!attachment?.content) continue;
        const block = `--- ${relative} ---\n${attachment.content}\n`;
        if (totalChars + block.length > 100_000) break;
        blocks.push(block);
        totalChars += block.length;
        if (visitedFiles >= 40 || totalChars >= 95_000) break;
      }
    }
    const note = `Selected folder: ${folderPath}\nIncluded up to 40 readable text files, excluding common generated folders and credential files.\n\n`;
    return `${note}${blocks.join("\n")}`.slice(0, 100_000);
  }

  public async openFileDialog(): Promise<void> {
    const selected = await vscode.window.showOpenDialog({
      canSelectFiles: true,
      canSelectFolders: false,
      canSelectMany: false,
      openLabel: "Open File",
    });
    if (selected?.length) await this.handleOpenFile(selected[0].fsPath);
  }

  public async openFolderAsWorkspace(): Promise<void> {
    const selected = await vscode.window.showOpenDialog({
      canSelectFiles: false,
      canSelectFolders: true,
      canSelectMany: false,
      openLabel: "Choose Workspace Folder",
    });
    if (!selected?.length) return;
    const choice = await vscode.window.showQuickPick([
      { label: "Open in a New Window", forceNewWindow: true },
      { label: "Replace the Current Window", forceNewWindow: false },
    ], { placeHolder: `Open ${selected[0].fsPath} as a workspace` });
    if (!choice) return;
    await vscode.commands.executeCommand(
      "vscode.openFolder",
      selected[0],
      { forceNewWindow: choice.forceNewWindow },
    );
  }

  private async handleOpenFile(filePath: string): Promise<void> {
    const workspaceFolder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "";
    const fullPath = path.isAbsolute(filePath)
      ? filePath
      : path.resolve(workspaceFolder, filePath);
    try {
      if ([".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"].includes(path.extname(fullPath).toLowerCase())) {
        await vscode.commands.executeCommand("vscode.open", vscode.Uri.file(fullPath));
        return;
      }
      const doc = await vscode.workspace.openTextDocument(fullPath);
      await vscode.window.showTextDocument(doc);
    } catch (err) {
      vscode.window.showErrorMessage(`Could not open file: ${filePath}`);
    }
  }

  public resolveWorkspaceTarget(): { targetPath: string; workspaceRoot?: string; source: string } {
    const config = vscode.workspace.getConfiguration("orchestratorChat");
    const workspaceFolders = vscode.workspace.workspaceFolders;
    if (workspaceFolders && workspaceFolders.length > 0) {
      const root = workspaceFolders[0].uri.fsPath;
      return { targetPath: root, workspaceRoot: root, source: "workspace" };
    }
    const activeDoc = vscode.window.activeTextEditor?.document;
    if (activeDoc && activeDoc.uri.scheme === "file" && fs.existsSync(activeDoc.fileName)) {
      const dir = path.dirname(activeDoc.fileName);
      return { targetPath: dir, workspaceRoot: dir, source: "active_file" };
    }
    const fallback = config.get<string>("projectPath", "C:\\Users\\heman\\AI-Agent-Workspace").trim()
      || "C:\\Users\\heman\\AI-Agent-Workspace";
    return { targetPath: fallback, workspaceRoot: fallback, source: "configured_default" };
  }

  public postWorkspaceInfo(overrideTargetPath?: string, overrideSource?: string): void {
    const resolved = this.resolveWorkspaceTarget();
    const targetPath = overrideTargetPath && overrideTargetPath.trim()
      ? path.resolve(overrideTargetPath.trim())
      : resolved.targetPath;
    this.post({
      type: "workspaceInfo",
      targetPath,
      workspaceRoot: resolved.workspaceRoot || targetPath,
      source: overrideSource || resolved.source,
    });
  }

  private readGitHeadContent(fullPath: string): string | undefined {
    try {
      const dir = fs.existsSync(fullPath) && fs.statSync(fullPath).isDirectory()
        ? fullPath
        : path.dirname(fullPath);
      const top = spawnSync("git", ["-C", dir, "rev-parse", "--show-toplevel"], {
        encoding: "utf8",
        windowsHide: true,
        timeout: 4000,
      });
      if (top.status !== 0 || !top.stdout.trim()) return undefined;
      const repoRoot = top.stdout.trim();
      const rel = path.relative(repoRoot, fullPath).replace(/\\/g, "/");
      if (!rel || rel.startsWith("..")) return undefined;
      const show = spawnSync("git", ["-C", repoRoot, "show", `HEAD:${rel}`], {
        encoding: "utf8",
        windowsHide: true,
        timeout: 4000,
      });
      if (show.status === 0) return show.stdout;
      return undefined;
    } catch {
      return undefined;
    }
  }

  private enrichChangedFiles(files: ChangedFile[], workspaceRoot?: string): ChangedFile[] {
    const resolved = resolveChangedFileStatuses(files, workspaceRoot);
    return resolved.map((file) => {
      const stats = this.pendingChanges.getDiffStatsForFile(file.path);
      const disp = formatDisplayFilePath(file.path, workspaceRoot);
      const rawStatus = String(file.status || "").toLowerCase();
      let status = rawStatus;
      const staged = this.pendingChanges.getStagedContent(file.path) !== undefined;
      if (staged && stats.inferredStatus) {
        status = stats.inferredStatus;
      } else if (rawStatus === "added" || rawStatus === "new") {
        status = "created";
      } else if (rawStatus === "verified" && stats.inferredStatus) {
        status = stats.inferredStatus;
      } else if ((rawStatus === "modified" || rawStatus === "changed") && stats.inferredStatus === "created") {
        status = "created";
      }
      return {
        path: file.path,
        status: status || "modified",
        additions: typeof file.additions === "number" ? file.additions : stats.additions,
        deletions: typeof file.deletions === "number" ? file.deletions : stats.deletions,
        outsideWorkspace: disp.outsideWorkspace,
        displayPath: disp.displayPath,
        ...(staged ? { review: "pending" as const } : file.review ? { review: file.review, undoable: file.undoable } : {}),
      };
    });
  }

  /** Drops review actions that can no longer be carried out, such as after a window reload. */
  private withCurrentReview(file: ChangedFile): ChangedFile {
    if (file.review === "pending" && this.pendingChanges.getStagedContent(file.path) === undefined) {
      return { ...file, review: undefined, undoable: undefined };
    }
    return file.undoable ? { ...file, undoable: this.pendingChanges.canUndo(file.path) } : file;
  }

  /** Records the user's decision on every card that shows the file and tells the webview. */
  private setFileReview(filePath: string, review: ChangedFile["review"], undoable = false): void {
    const same = (file: ChangedFile) => sameEditorPath(file.path, filePath)
      && (file.review === "pending" || file.undoable === true);
    const update = (files: ChangedFile[]) => files.map((file) => (same(file) ? { ...file, review, undoable } : file));
    this.lastChangedFiles = update(this.lastChangedFiles);
    for (const message of this.messages) {
      if (message.filesChanged) message.filesChanged = update(message.filesChanged);
    }
    this.post({ type: "fileReview", path: filePath, review, undoable });
    this.reviewedFiles.add(filePath);
  }

  /** A run in progress owns the saved state, so nothing is reported while one is active. */
  private reportReviewResolved(): void {
    if (this.busy || this.reviewedFiles.size === 0 || this.pendingChanges.hasStagedChanges()) return;
    const files = [...this.reviewedFiles];
    this.reviewedFiles.clear();
    this.onReviewResolved?.(files);
  }

  private postDiffReview(): void {
    this.post(this.pendingChanges.hasStagedChanges()
      ? { type: "SHOW_DIFF_REVIEW", summary: this.pendingChanges.getSummary() }
      : { type: "HIDE_DIFF_REVIEW" });
  }

  private async saveActiveSession(): Promise<void> {
    const sessions = this.getSessions();
    const active = sessions.find((session) => session.id === this.activeSessionId);
    if (!active) return;
    active.messages = [...this.messages];
    active.tokenUsage = this.tokenMeter.snapshot();
    await this.saveSessions(sessions);
  }

  private hasUnsavedEdits(filePath: string): boolean {
    return vscode.workspace.textDocuments.some((doc) =>
      doc.isDirty && doc.uri.scheme === "file" && sameEditorPath(doc.fileName, filePath));
  }

  private async handleAcceptFile(filePath: string): Promise<void> {
    if (this.busy) return;
    try {
      if (!this.pendingChanges.commitFile(filePath)) return;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      void vscode.window.showErrorMessage(`Could not write ${path.basename(filePath)}: ${detail}`);
      return;
    }
    this.setFileReview(filePath, "accepted", this.pendingChanges.canUndo(filePath));
    this.postDiffReview();
    this.setStatus(`Accepted ${path.basename(filePath)}.`);
    this.reportReviewResolved();
    await this.saveActiveSession();
  }

  /** Drops a staged file, or restores the earlier content of one that was already accepted. */
  private async handleRevertFile(filePath: string): Promise<void> {
    if (this.busy) return;
    const name = path.basename(filePath);
    if (!this.pendingChanges.discardFile(filePath)) {
      const plan = this.pendingChanges.planUndo(filePath);
      if (!plan.ok || this.hasUnsavedEdits(filePath)) {
        const reason = plan.ok ? "It has unsaved edits in the editor. Save or undo them first." : plan.message;
        void vscode.window.showInformationMessage(`${name} was not reverted. ${reason}`);
        return;
      }
      const uri = vscode.Uri.file(plan.filePath);
      try {
        if (plan.restore === null) {
          await vscode.workspace.fs.delete(uri, { useTrash: true });
        } else {
          await vscode.workspace.fs.writeFile(uri, plan.restore);
        }
      } catch (error) {
        const detail = error instanceof Error ? error.message : String(error);
        void vscode.window.showErrorMessage(`Could not revert ${name}: ${detail}`);
        return;
      }
      this.pendingChanges.forgetAccepted(filePath);
    }
    this.setFileReview(filePath, "reverted");
    this.postDiffReview();
    this.setStatus(`Reverted ${name}.`);
    this.reportReviewResolved();
    await this.saveActiveSession();
  }

  private async handleRevealInExplorer(filePath: string): Promise<void> {
    const workspaceFolder = this.activeWorkspaceRoot || vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "";
    const fullPath = path.isAbsolute(filePath)
      ? path.resolve(filePath)
      : path.resolve(workspaceFolder, filePath);
    const uri = vscode.Uri.file(fullPath);
    try {
      const inside = !formatDisplayFilePath(fullPath, workspaceFolder).outsideWorkspace;
      if (inside) {
        await vscode.commands.executeCommand("revealInExplorer", uri);
      } else {
        await vscode.commands.executeCommand("revealFileInOS", uri);
      }
    } catch {
      try {
        await vscode.commands.executeCommand("revealFileInOS", uri);
      } catch {
        vscode.window.showErrorMessage(`Could not reveal path: ${filePath}`);
      }
    }
  }

  private async handleOpenDiff(filePath: string): Promise<void> {
    const workspaceFolder = this.activeWorkspaceRoot || vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "";
    const fullPath = path.isAbsolute(filePath)
      ? path.resolve(filePath)
      : path.resolve(workspaceFolder, filePath);
    const encoded = encodeURIComponent(fullPath);
    const name = path.basename(fullPath);
    try {
      if (this.pendingChanges.getStagedContent(fullPath) !== undefined) {
        await this.handleOpenStagedDiff(fullPath);
        return;
      }
      const beforeUri = vscode.Uri.parse(`vega-before:/${encoded}`);
      const afterExists = fs.existsSync(fullPath);
      if (afterExists) {
        const afterUri = vscode.Uri.file(fullPath);
        const snap = this.pendingChanges.getSnapshot(fullPath);
        const label = snap
          ? (snap.existed ? `${name} (Before ↔ After)` : `${name} (Empty ↔ Created)`)
          : (this.readGitHeadContent(fullPath) !== undefined ? `${name} (HEAD ↔ Working Tree)` : `${name} (Empty ↔ Created)`);
        await vscode.commands.executeCommand("vscode.diff", beforeUri, afterUri, label);
        return;
      }
      await vscode.commands.executeCommand("git.openChange", vscode.Uri.file(fullPath));
    } catch {
      try {
        await vscode.commands.executeCommand("git.openChange", vscode.Uri.file(fullPath));
      } catch {
        try {
          const doc = await vscode.workspace.openTextDocument(fullPath);
          await vscode.window.showTextDocument(doc);
        } catch {
          vscode.window.showErrorMessage(`Could not open diff for: ${filePath}`);
        }
      }
    }
  }

  private stopCurrentRun(): void {
    this.stopRequested = true;
    this.finishPendingApproval(null);
    this.finishPendingToolPrompt(false);
    if (this.activeProcess && this.activeProcess.exitCode === null) {
      terminateChildProcessTree(this.activeProcess);
      this.activeProcess = undefined;
      this.setStatus("Stopped by user.");
    }
  }

  private async submit(message: Extract<WebviewMessage, { type: "send" }>): Promise<void> {
    if (this.busy) {
      return;
    }
    let text: string;
    try {
      text = validateChatMessage(message.text);
    } catch (error) {
      this.post({
        type: "error",
        text: redactSecrets(error instanceof Error ? error.message : String(error)),
      });
      return;
    }

    // Process workflow + slash commands
    let chatMode = message.chatMode;
    let executionMode = message.executionMode;
    if (message.workflow === "ask") {
      chatMode = "ask";
      executionMode = "interactive";
    } else if (message.workflow === "plan") {
      chatMode = "agent";
      executionMode = "plan";
    } else if (message.workflow === "agent") {
      chatMode = "agent";
      executionMode = "interactive";
    }
    if (text.startsWith("/clear")) {
      await this.createNewSession();
      return;
    }
    if (text.startsWith("/explain")) {
      chatMode = "ask";
      text = text.replace(/^\/explain\s*/i, "").trim() || "Explain the active file and selection.";
    } else if (text.startsWith("/plan")) {
      executionMode = "plan";
      text = text.replace(/^\/plan\s*/i, "").trim() || "Create a step-by-step implementation plan for the requested task.";
    } else if (text.startsWith("/fix")) {
      text = text.replace(/^\/fix\s*/i, "").trim() || "Investigate and fix the errors in the project.";
    } else if (text.startsWith("/tests")) {
      text = text.replace(/^\/tests\s*/i, "").trim() || "Generate comprehensive tests for this code.";
    } else if (text.startsWith("/refactor")) {
      text = text.replace(/^\/refactor\s*/i, "").trim() || "Refactor this code to improve structure and readability.";
    }

    // Prepare attached files and context references
    const attachedFiles: AttachedFile[] = message.attachedFiles ? [...message.attachedFiles] : [];
    let activeFileContext: AttachedFile | undefined;
    const activeEditor = message.includeActiveEditor ? this.activeEditorInfo : null;
    if (activeEditor) {
      const editor = vscode.window.activeTextEditor;
      if (editor && sameEditorPath(editor.document.fileName, activeEditor.fsPath)) {
        const buffer = createActiveEditorContext({
          name: activeEditor.name,
          relativePath: activeEditor.relativePath,
          fsPath: activeEditor.fsPath,
          selection: activeEditor.selection,
        }, editor.document.getText(), "buffer");
        if (!buffer) {
          void vscode.window.showInformationMessage("Active file is a credential or private-key file and was excluded from context.");
        } else {
          activeFileContext = buffer;
        }
      } else if (activeEditor.content) {
        activeFileContext = {
          ...activeEditor,
          content: activeEditor.content,
          type: "active-editor-selection",
        };
      }
    }
    if (/@terminal\b/i.test(text)) {
      try {
        const terminal = vscode.window.activeTerminal;
        if (terminal) {
          const capture = this.terminalOutput.get(terminal);
          const output = capture?.output
            .replace(/\u001b\][^\u0007]*(?:\u0007|\u001b\\)/g, "")
            .replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, "")
            .replace(/\u001b[@-Z\\-_]/g, "");
          const status = capture?.running
            ? "running"
            : capture?.exitCode === undefined
              ? "finished; exit status unavailable"
              : `finished; exit code ${capture.exitCode}`;
          attachedFiles.push({
            name: "Active Terminal",
            relativePath: "terminal:active",
            fsPath: "terminal:active",
            content: capture
              ? `Active terminal: ${terminal.name}\nMost recent command run through Orchestrator Chat: ${capture.command}\nStatus: ${status}\nCaptured output (limited to the most recent ${MAX_TERMINAL_OUTPUT_CHARS} characters):\n${redactSecrets(output || "(no output captured yet)")}`
              : `Active terminal: ${terminal.name}\nNo terminal output has been captured through Orchestrator Chat yet. Use the approved Run action on a code block to capture that command's output.`,
          });
        } else {
          attachedFiles.push({
            name: "Active Terminal",
            relativePath: "terminal:active",
            fsPath: "terminal:active",
            content: "No active integrated terminal is available.",
          });
        }
      } catch {}
    }
    if (/@workspace\b/i.test(text)) {
      try {
        const files = await vscode.workspace.findFiles("**/*", "**/node_modules/**", 40);
        const map = files.map((f) => vscode.workspace.asRelativePath(f)).join("\n");
        attachedFiles.push({
          name: "Workspace Structure",
          relativePath: "workspace:overview",
          fsPath: "workspace:overview",
          content: `Workspace structure (files):\n${map}`,
        });
      } catch {}
    }

    this.stopRequested = false;
    this.busy = true;
    this.output = "";
    this.lastChangedFiles = [];
    this.currentActivitySteps = [];
    this.pendingChanges.clearSnapshots();
    this.pendingChanges.forgetAccepted();
    this.tokenMeter.startTurn();
    const live: LiveTurn = { startedAt: Date.now(), text: "", preview: "" };
    this.liveTurn = live;
    this.messages.push({ role: "user", text });
    this.post({ type: "append", message: this.messages[this.messages.length - 1] });
    this.post({ type: "clearOutput" });
    this.setStatus("Starting...");
    this.post({ type: "busy", value: true });
    this.onRunStateChange?.();

    this.post({ type: "streamStart", startedAt: live.startedAt });
    this.postTokenUsage();

    try {
      const config = vscode.workspace.getConfiguration("orchestratorChat");
      const pythonExecutable = config.get<string>("pythonPath", "python").trim() || "python";

      const resolvedTarget = this.resolveWorkspaceTarget();
      const workspaceFolders = vscode.workspace.workspaceFolders;
      const activeFilePath = activeFileContext && typeof activeFileContext.fsPath === "string" && !activeFileContext.fsPath.startsWith("untitled:") && path.isAbsolute(activeFileContext.fsPath)
        ? activeFileContext.fsPath
        : undefined;
      const openedFolder = workspaceFolders && workspaceFolders.length > 0
        ? workspaceFolders[0].uri.fsPath
        : (activeFilePath && fs.existsSync(activeFilePath) ? path.dirname(activeFilePath) : undefined);
      const targetProject = openedFolder || resolvedTarget.targetPath;
      this.activeWorkspaceRoot = targetProject;
      this.postWorkspaceInfo(targetProject, openedFolder ? "workspace" : resolvedTarget.source);

      const configuredScript = config.get<string>("orchestratorPath", "").trim();
      const orchestratorScript = findOrchestratorScript(this.extensionRoot.fsPath, configuredScript);

      let contextFilesPayload: string | undefined;
      if (attachedFiles.length > 0) {
        contextFilesPayload = JSON.stringify(attachedFiles);
      }

      const historyTurns = this.messages.slice(-8).map((m) => ({
        role: m.role,
        content: m.text,
      }));

      const autoApproveConfig = config.get<boolean>("autoApprove", true);
      const resolvedPolicy: "manual" | "safe_auto" = message.executionPolicy === "ask_before_edits"
        ? "manual"
        : message.executionPolicy === "auto_approve_safe"
          ? "safe_auto"
          : message.permissions === "manual"
            ? "manual"
            : message.permissions === "auto" || message.permissions === "safe_auto"
              ? "safe_auto"
              : (autoApproveConfig ? "safe_auto" : "manual");
      this.activeTurnPermissions = resolvedPolicy;
      const isAutoApprove = resolvedPolicy === "safe_auto";

      const result = await this.runGate.run(() => runOrchestratorTask({
        pythonExecutable,
        orchestratorScript,
        projectPath: targetProject,
        projectDir: targetProject,
        task: text,
        chatMode,
        executionMode,
        optimizeTier: message.optimizeTier,
        preferredAgent: message.preferredAgent,
        permissions: resolvedPolicy,
        autoApprove: isAutoApprove,
        confirm: isAutoApprove,
        contextFiles: contextFilesPayload,
        activeFile: activeFileContext,
        activeEditorBufferIncluded: activeFileContext?.type === "active-editor-buffer",
        attachedFiles,
        conversationHistory: historyTurns,
        uiMode: true,
        stagedReview: true,
        wasCancelled: () => this.stopRequested,
        processRef: (proc) => {
          this.activeProcess = proc;
          // Stop may have been pressed while the run was still being prepared.
          if (this.stopRequested) this.stopCurrentRun();
        },
        onBackendInfo: (info) => {
          this.post({ type: "backendInfo", info });
        },
        onActiveModel: (info) => {
          this.activeModelInfo = info;
          this.post({ type: "activeModel", info });
        },
        onTokenUsage: (usage) => {
          this.tokenMeter.record(usage);
          if (usage.phase === "preflight" && live.preview) {
            // A new request starts, so the raw text of the previous one is out of date.
            live.preview = "";
            this.post({ type: "streamPreviewReset" });
          }
          const active = this.activeModelInfo;
          if (usage.provider && usage.model && (active?.provider !== usage.provider || active?.model !== usage.model)) {
            this.activeModelInfo = {
              agent: usage.agent,
              label: "",
              provider: usage.provider,
              model: usage.model,
            };
            this.post({ type: "activeModel", info: this.activeModelInfo });
          }
          this.postTokenUsage();
        },
        onAnswerReset: () => this.setDraftAside(live),
        onFailover: (event) => {
          this.setDraftAside(live);
          this.updateSteps(addFailoverStep(this.currentActivitySteps, event));
          this.post({ type: "failoverEvent", event });
          this.appendOutput(
            `Failover: ${routeLabel(event.fromProvider, event.fromModel)} → ${routeLabel(event.toProvider, event.toModel)}`
            + `${event.statusCode ? ` (HTTP ${event.statusCode})` : ""}`
            + `${event.reason ? `: ${event.reason}` : ""}\n`,
          );
        },
        onProviderError: (error) => {
          this.updateSteps(addProviderErrorStep(this.currentActivitySteps, error));
          this.post({ type: "providerError", error });
          this.appendOutput(`Provider error (${routeLabel(error.provider, error.model)}): ${error.reason}\n`);
        },
        onActivityStep: (step) => {
          if (step.path && (step.kind === "create" || step.kind === "edit" || step.kind === "delete")) {
            this.pendingChanges.captureSnapshot(step.path);
          }
          this.updateSteps(mergeActivityStep(this.currentActivitySteps, step));
        },
        onStageFile: (filePath, content) => {
          this.pendingChanges.captureSnapshot(filePath);
          this.pendingChanges.stageFile(filePath, content);
        },
        onFilesChanged: (files) => {
          this.lastChangedFiles = this.enrichChangedFiles(files, targetProject)
            .filter((file) => this.changedDuringTurn(file.path, targetProject, live.startedAt));
          this.post({ type: "filesChanged", files: this.lastChangedFiles });
        },
        onTextChunk: (chunk) => {
          live.text += chunk;
          live.preview = "";
          this.post({ type: "streamChunk", text: chunk });
        },
        onTextDelta: (delta) => {
          live.preview += delta;
          this.post({ type: "streamPreview", text: delta });
        },
        onTargetDestination: (summary) => {
          if (summary) {
            this.appendOutput(`${summary}\n`);
            const pathMatch = summary.match(/([A-Za-z]:\\[^\r\n"'`<>|*?\]]+)/);
            if (pathMatch) {
              const candidate = pathMatch[1].trim().replace(/[.,;:)\]]+$/, "");
              const root = fs.existsSync(candidate) && fs.statSync(candidate).isFile()
                ? path.dirname(candidate)
                : candidate;
              if (!sameEditorPath(root, targetProject)) this.postWorkspaceInfo(root, "dynamic_target");
            }
          }
        },
        onAgentProgress: (summary) => {
          if (summary) {
            this.appendOutput(`${summary}\n`);
          }
        },
        onTargetVerified: (summary) => {
          if (summary) {
            this.appendOutput(`${summary}\n`);
          }
        },
        onToolPrompt: (prompt) => this.requestToolPrompt(prompt.id, prompt.command),
        onEditorBufferHandoff: async (request) => {
          if (isAutoApprove) {
            return "send";
          }
          const choice = await this.requestApproval({
            kind: "tool",
            title: "Share the open file with the next agent?",
            detail: `The task is moving to ${request.agent} (${request.provider} / ${request.model}). Send it the full text of ${request.file}, including unsaved edits? Recognized secrets are redacted.`,
            choices: [
              { index: 1, label: "Send once", kind: "allow_once" },
              { index: 2, label: "Continue without it", kind: "omit" },
              { index: 3, label: "Stop task", kind: "reject_once" },
            ],
          });
          if (choice === 1) return "send";
          if (choice === 2) return "omit";
          return "stop";
        },
        onOutput: (chunk) => this.appendOutput(chunk),
        onStatus: (status) => this.setStatus(status),
        onApproval: (request) => this.requestApproval(request),
      }));

      const stoppedByUser = this.stopRequested;
      const failed = !stoppedByUser
        && (result.exitCode !== 0 || !["completed", "cancelled_before_start"].includes(result.status));
      const rawFinalText = stoppedByUser
        ? "Run stopped by user. Review any changes made before cancellation."
        : (live.text.trim() || result.summary || "No response generated.").trim();
      this.addUnreportedStagedFiles(targetProject);
      const cleanText = cleanAssistantDisplayText(rawFinalText);
      const finalText = this.lastChangedFiles.length > 0
        ? withoutPatchBlocks(cleanText) || "The changes are ready for you to review."
        : cleanText;
      this.finishTurn(live, finalText, stoppedByUser ? "stopped" : failed ? "failed" : "completed");

      await this.ensureActiveSession(text);

      this.postDiffReview();

      this.setStatus(stoppedByUser
        ? "Stopped by user."
        : result.status === "completed"
          ? "Ready."
          : result.status === "cancelled_before_start"
            ? "Cancelled before an agent was launched."
            : `Finished: ${result.status}`);
    } catch (error) {
      const detail = redactSecrets(error instanceof Error ? error.message : String(error));
      this.finishTurn(live, detail, "failed");
      this.setStatus("Orchestrator process failed.");
      await this.ensureActiveSession(text);
    } finally {
      this.busy = false;
      this.liveTurn = undefined;
      this.activeProcess = undefined;
      this.stopRequested = false;
      this.activeTurnPermissions = undefined;
      this.finishPendingApproval(null);
      this.finishPendingToolPrompt(false);
      this.post({ type: "busy", value: false });
      this.onRunStateChange?.();
    }
  }

  /** Text of a failed agent or a finished working step goes under its step, not into the answer. */
  private setDraftAside(live: LiveTurn): void {
    const draft = cleanAssistantDisplayText(live.text || live.preview);
    live.text = "";
    live.preview = "";
    this.updateSteps(attachDraft(this.currentActivitySteps, draft));
    this.post({ type: "streamReset" });
  }

  private updateSteps(steps: ActivityStep[]): void {
    this.currentActivitySteps = steps;
    this.post({ type: "activityStep", steps });
  }

  /** The backend may list everything git calls uncommitted, including changes made before this turn. */
  private changedDuringTurn(filePath: string, workspaceRoot: string, startedAt: number): boolean {
    const fullPath = path.resolve(workspaceRoot, filePath);
    if (this.pendingChanges.getStagedContent(fullPath) !== undefined) return true;
    try {
      const stat = fs.statSync(fullPath);
      return stat.isDirectory() || Math.max(stat.mtimeMs, stat.ctimeMs) >= startedAt;
    } catch {
      // Deleting a file updates its folder.
      try {
        return fs.statSync(path.dirname(fullPath)).mtimeMs >= startedAt;
      } catch {
        return true;
      }
    }
  }

  /** A run that stops early never reports its files, but the staged ones still need a decision. */
  private addUnreportedStagedFiles(workspaceRoot: string): void {
    const staged = this.pendingChanges.getSummary().details
      .filter((item) => !this.lastChangedFiles.some((file) => sameEditorPath(file.path, item.filePath)))
      .filter((item) => this.pendingChanges.hasSnapshot(item.filePath))
      .map((item) => ({ path: item.filePath, status: item.status }));
    if (staged.length > 0) {
      this.lastChangedFiles = this.enrichChangedFiles([...this.lastChangedFiles, ...staged], workspaceRoot);
    }
  }

  private finishTurn(live: LiveTurn, text: string, outcome: TurnSummary["outcome"]): void {
    this.tokenMeter.settle();
    this.liveTurn = undefined;
    this.currentActivitySteps = closeSteps(this.currentActivitySteps, outcome === "completed" ? "done" : "error");
    const message: ChatMessage = {
      role: "assistant",
      text,
      error: outcome === "failed",
      filesChanged: this.lastChangedFiles.length > 0 ? [...this.lastChangedFiles] : undefined,
      activitySteps: this.currentActivitySteps.length > 0 ? [...this.currentActivitySteps] : undefined,
      turn: {
        outcome,
        durationMs: Date.now() - live.startedAt,
        tokens: this.tokenMeter.snapshot().turn,
      },
    };
    this.messages.push(message);
    this.postTokenUsage();
    this.post({ ...message, type: "streamEnd" });
  }

  private async requestToolPrompt(id: string, command: string): Promise<boolean> {
    const config = vscode.workspace.getConfiguration("orchestratorChat");
    const autoApprove = config.get<boolean>("autoApprove", true);
    const policy = this.activeTurnPermissions ?? (autoApprove ? "safe_auto" : "manual");
    const risk = classifyToolActionRisk(command, this.activeWorkspaceRoot);
    if (policy === "safe_auto" && !risk.requiresApproval) {
      return true;
    }
    if (this.pendingToolPrompt) {
      this.finishPendingToolPrompt(false);
    }
    return new Promise<boolean>((resolve) => {
      this.pendingToolPrompt = {
        id,
        command,
        reason: risk.reason,
        outsideWorkspace: Boolean(risk.outsideWorkspace),
        resolve,
      };
      this.post({
        type: "toolPrompt",
        id,
        command: redactSecrets(command),
        reason: risk.reason,
        outsideWorkspace: Boolean(risk.outsideWorkspace),
      });
    });
  }

  private resolveToolDecision(id: string, approved: boolean): void {
    if (this.pendingToolPrompt?.id !== id) return;
    this.finishPendingToolPrompt(approved);
  }

  private finishPendingToolPrompt(approved: boolean): void {
    const pending = this.pendingToolPrompt;
    if (!pending) return;
    this.pendingToolPrompt = undefined;
    this.post({ type: "toolPromptResolved", id: pending.id, approved });
    pending.resolve(approved);
  }

  private async requestApproval(
    request: ApprovalRequest,
  ): Promise<number | null> {
    const config = vscode.workspace.getConfiguration("orchestratorChat");
    const autoApprove = config.get<boolean>("autoApprove", true);
    const policy = this.activeTurnPermissions ?? (autoApprove ? "safe_auto" : "manual");
    const risk = request.kind === "tool"
      ? classifyToolActionRisk(request.detail || request.title, this.activeWorkspaceRoot)
      : { requiresApproval: false, outsideWorkspace: false };
    if (policy === "safe_auto" && !risk.requiresApproval) {
      return 1;
    }
    if (this.pendingApproval) {
      this.finishPendingApproval(null);
    }
    const requestId = `approval-${Date.now()}-${++this.nextApprovalId}`;
    return new Promise<number | null>((resolve) => {
      this.pendingApproval = { requestId, request, resolve };
      this.post({ type: "approval", requestId, request });
    });
  }

  private resolveApproval(requestId: string, choice: number | null): void {
    if (this.pendingApproval?.requestId !== requestId) return;
    const { request } = this.pendingApproval;
    const validChoice = request.kind === "start"
      ? choice === 1 || choice === null
      : choice === null || request.choices.some((item) => item.index === choice);
    if (!validChoice) return;
    this.finishPendingApproval(choice);
  }

  private finishPendingApproval(choice: number | null): void {
    const pending = this.pendingApproval;
    if (!pending) return;
    this.pendingApproval = undefined;
    this.post({ type: "approvalResolved", requestId: pending.requestId });
    pending.resolve(choice);
  }

  private appendOutput(text: string): void {
    this.output = (this.output + text).slice(-100_000);
    this.post({ type: "output", text: redactSecrets(text) });
  }

  private async handleOpenStagedDiff(targetPath: string): Promise<void> {
    try {
      const resolved = path.resolve(targetPath);
      const encoded = encodeURIComponent(resolved);
      const originalUri = fs.existsSync(resolved)
        ? vscode.Uri.file(resolved)
        : vscode.Uri.parse(`vega-original:/${encoded}`);
      const stagedUri = vscode.Uri.parse(`vega-staged:/${encoded}`);
      await vscode.commands.executeCommand(
        "vscode.diff",
        originalUri,
        stagedUri,
        `${path.basename(resolved)} (Original ↔ Staged)`,
      );
    } catch (err) {
      void vscode.window.showErrorMessage(`Could not open staged diff: ${String(err)}`);
    }
  }

  /**
   * Re-checks the last run's changed files against disk (after staged files
   * have been written) and pushes an updated card so newly written files show
   * CREATED/MODIFIED instead of MISSING.
   */
  private refreshChangedFileStatuses(): void {
    if (this.lastChangedFiles.length === 0) {
      return;
    }
    const refreshed = this.enrichChangedFiles(this.lastChangedFiles, this.activeWorkspaceRoot);
    const before = JSON.stringify(this.lastChangedFiles);
    const after = JSON.stringify(refreshed);
    this.lastChangedFiles = refreshed;
    if (before !== after) {
      this.post({ type: "filesChanged", files: refreshed });
      const lastMessage = this.messages[this.messages.length - 1];
      if (lastMessage && lastMessage.role === "assistant") {
        lastMessage.filesChanged = refreshed;
      }
    }
  }

  private async handleAcceptAllStagedChanges(): Promise<void> {
    try {
      const result = this.pendingChanges.commitAll();
      for (const file of result.files) this.setFileReview(file, "accepted", this.pendingChanges.canUndo(file));
      this.refreshChangedFileStatuses();
      this.setStatus(`Accepted ${result.committedCount} staged file(s).`);
      this.post({
        type: "HIDE_DIFF_REVIEW",
        action: "accepted",
        count: result.committedCount,
      });
      this.reportReviewResolved();
      await this.saveActiveSession();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      void vscode.window.showErrorMessage(`Failed to commit staged changes: ${msg}`);
      this.setStatus("Failed to commit staged changes.");
    }
  }

  private handleRejectAllStagedChanges(): void {
    const { files } = this.pendingChanges.getSummary();
    const result = this.pendingChanges.discardAll();
    for (const file of files) this.setFileReview(file, "reverted");
    void this.saveActiveSession();
    this.setStatus(`Rejected ${result.discardedCount} staged file(s).`);
    this.post({
      type: "HIDE_DIFF_REVIEW",
      action: "rejected",
      count: result.discardedCount,
    });
    this.reportReviewResolved();
  }

  private setStatus(text: string): void {
    this.currentStatus = redactSecrets(text);
    this.post({ type: "status", text: this.currentStatus });
  }

  private post(message: unknown): void {
    try {
      this.view?.webview.postMessage(message)?.then(undefined, (err) => {
        console.error("Webview postMessage rejected:", err);
      });
    } catch (err) {
      console.error("Failed to post message to webview:", err);
    }
  }
}

function getNonce(): string {
  return randomBytes(24).toString("base64url");
}

function sameEditorPath(left: string, right: string): boolean {
  return path.resolve(left).toLowerCase() === path.resolve(right).toLowerCase();
}

export function activate(context: vscode.ExtensionContext): void {
  const provider = new OrchestratorChatView(context.extensionUri, context);

  // Status Bar Live Execution Monitor
  const statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBarItem.command = "orchestratorChat.statusBarAction";
  statusBarItem.text = "$(check) Orchestrator: Idle";
  statusBarItem.tooltip = "Orchestrator: Idle\nClick for actions (Timeline, Reset State, Chat).";
  statusBarItem.show();

  const getStatePath = () => {
    const configuredScript = vscode.workspace.getConfiguration("orchestratorChat")
      .get<string>("orchestratorPath", "").trim();
    const orchestratorScript = findOrchestratorScript(context.extensionPath, configuredScript);
    return path.join(path.dirname(orchestratorScript), "state", "latest.json");
  };

  const updateStatusBar = () => {
    try {
      const statePath = getStatePath();
      let rawState: Record<string, unknown> | null = null;
      if (fs.existsSync(statePath)) {
        const raw = fs.readFileSync(statePath, "utf8");
        const parsed: unknown = JSON.parse(raw.replace(/^\uFEFF/, ""));
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          rawState = parsed as Record<string, unknown>;
        }
      }
      const derived = deriveOrchestratorState(rawState, {
        isBusy: provider.isBusy(),
        isProcessAliveFn: isProcessAlive,
        hasStagedChanges: provider.pendingChanges.hasStagedChanges(),
      });
      statusBarItem.text = derived.statusBarText;
      statusBarItem.backgroundColor = derived.statusBarBg === "error"
        ? new vscode.ThemeColor("statusBarItem.errorBackground")
        : derived.statusBarBg === "warning"
          ? new vscode.ThemeColor("statusBarItem.warningBackground")
          : undefined;
      statusBarItem.tooltip = derived.kind === "running" || derived.kind === "idle"
        ? new vscode.MarkdownString(derived.tooltip)
        : derived.tooltip;
      provider.pushOrchestratorState(derived);
    } catch {
      // Ignore transient read errors during atomic state writes
    }
  };

  const statusTimer = setInterval(updateStatusBar, 1500);
  provider.onRunStateChange = () => updateStatusBar();
  provider.onReviewResolved = (files) => {
    void clearStagedReviewState(getStatePath(), files).catch(() => false).then(updateStatusBar);
  };
  updateStatusBar();

  const showTimelineCmd = vscode.commands.registerCommand("orchestratorChat.showTimeline", async () => {
    try {
      const statePath = getStatePath();
      if (!fs.existsSync(statePath)) {
        vscode.window.showInformationMessage("Orchestrator: No task runs recorded yet.");
        return;
      }
      const raw = fs.readFileSync(statePath, "utf8");
      const state = JSON.parse(raw);
      const doc = await vscode.workspace.openTextDocument({
        language: "markdown",
        content: formatTimelineMarkdown(state),
      });
      await vscode.window.showTextDocument(doc, { preview: true, viewColumn: vscode.ViewColumn.Beside });
    } catch (err) {
      vscode.window.showErrorMessage(`Failed to open timeline: ${err}`);
    }
  });

  const stagedChangeEmitter = new vscode.EventEmitter<vscode.Uri>();
  const decodeStagedUriPath = (uri: vscode.Uri): string => {
    const raw = uri.path.startsWith("/") ? uri.path.slice(1) : uri.path;
    try {
      return decodeURIComponent(raw);
    } catch {
      return raw;
    }
  };

  const stagedContentProvider: vscode.TextDocumentContentProvider = {
    onDidChange: stagedChangeEmitter.event,
    provideTextDocumentContent(uri: vscode.Uri): string {
      const targetPath = decodeStagedUriPath(uri);
      return provider.pendingChanges.getStagedContent(targetPath) ?? "";
    },
  };

  const originalContentProvider: vscode.TextDocumentContentProvider = {
    provideTextDocumentContent(uri: vscode.Uri): string {
      const targetPath = decodeStagedUriPath(uri);
      return provider.pendingChanges.getOriginalContent(targetPath);
    },
  };

  const beforeContentProvider: vscode.TextDocumentContentProvider = {
    provideTextDocumentContent(uri: vscode.Uri): string {
      const targetPath = decodeStagedUriPath(uri);
      return provider.getBeforeContent(targetPath);
    },
  };

  const unsubscribePending = provider.pendingChanges.onDidChange((changedPath) => {
    if (changedPath) {
      stagedChangeEmitter.fire(vscode.Uri.parse(`vega-staged:/${encodeURIComponent(changedPath)}`));
    }
  });

  const resetStateCmd = vscode.commands.registerCommand("orchestratorChat.resetState", async () => {
    const configuredScript = vscode.workspace.getConfiguration("orchestratorChat")
      .get<string>("orchestratorPath", "").trim();
    const orchestratorScript = findOrchestratorScript(context.extensionPath, configuredScript);
    provider.resetInternalState();
    const res = await resetOrchestratorRunState(orchestratorScript);
    updateStatusBar();
    if (res.success) {
      vscode.window.showInformationMessage(`Vega Orchestrator: ${res.message}`);
    } else {
      vscode.window.showWarningMessage(`Vega Orchestrator: ${res.message}`);
    }
  });

  const statusBarActionCmd = vscode.commands.registerCommand("orchestratorChat.statusBarAction", async () => {
    const selected = await vscode.window.showQuickPick([
      { label: "$(history) View Execution Timeline & Diagnostics", action: "timeline" },
      { label: "$(refresh) Reset Orchestrator Run State & Lock", action: "reset" },
      { label: "$(comment-discussion) Open Orchestrator Chat", action: "chat" },
    ], { placeHolder: "AI Agent Orchestrator Actions" });

    if (!selected) return;
    if (selected.action === "timeline") {
      await vscode.commands.executeCommand("orchestratorChat.showTimeline");
    } else if (selected.action === "reset") {
      await vscode.commands.executeCommand("orchestratorChat.resetState");
    } else if (selected.action === "chat") {
      await vscode.commands.executeCommand("orchestratorChat.open");
    }
  });

  context.subscriptions.push(
    statusBarItem,
    showTimelineCmd,
    statusBarActionCmd,
    resetStateCmd,
    stagedChangeEmitter,
    { dispose: () => { unsubscribePending(); provider.pendingChanges.dispose(); } },
    vscode.workspace.registerTextDocumentContentProvider("vega-staged", stagedContentProvider),
    vscode.workspace.registerTextDocumentContentProvider("vega-original", originalContentProvider),
    vscode.workspace.registerTextDocumentContentProvider("vega-before", beforeContentProvider),
    { dispose: () => clearInterval(statusTimer) },
    vscode.window.registerWebviewViewProvider("orchestratorChat.view", provider, {
      webviewOptions: { retainContextWhenHidden: true },
    }),
    vscode.commands.registerCommand("orchestratorChat.open", async () => {
      await vscode.commands.executeCommand("workbench.view.extension.orchestratorChat");
      await vscode.commands.executeCommand("orchestratorChat.view.focus");
    }),
    vscode.commands.registerCommand("orchestratorChat.openFile", () => provider.openFileDialog()),
    vscode.commands.registerCommand("orchestratorChat.openFolder", () => provider.openFolderAsWorkspace()),
  );
}
type TimelineAttempt = {
  agent?: string;
  outcome?: string;
  error?: string;
  started_at?: string;
  finished_at?: string;
};

type TimelineEvent = {
  event_id?: unknown;
  event_type?: unknown;
  timestamp?: string;
  agent_name?: string;
  current_status?: unknown;
  sanitized_reason?: string;
};

function formatTimelineMarkdown(state: Record<string, unknown>): string {
  const runId = String(state.run_id || "latest");
  let status = String(state.status || "IDLE").toUpperCase();
  if (status === "RUNNING" && !isProcessAlive(Number(state.pid))) {
    status = "RUN NOT ACTIVE — saved state may be stale";
  }
  const task = String(state.active_task || state.original_task || "No task description");
  const target = String(state.target_file || state.project_path || "C:\\Users\\heman\\AI-Agent-Workspace");
  const activeAgent = String(state.active_agent || "None");
  const attempts = Array.isArray(state.attempts) ? (state.attempts as TimelineAttempt[]) : [];
  const events = Array.isArray(state.events) ? (state.events as TimelineEvent[]) : [];

  const result: string[] = [];
  result.push("# ⚡ AI Agent Orchestrator — Execution Timeline\n");
  result.push("## Run Overview");
  result.push("- **Run ID:** `" + runId + "`");
  result.push("- **Overall Status:** `" + status + "`");
  result.push("- **Active Executing Agent:** `" + activeAgent + "`");
  result.push("- **Target Destination:** `" + target + "`");
  result.push("- **Task Prompt:** " + task + "\n");

  result.push("## Agent Cascade Attempts (" + attempts.length + ")\n");
  if (attempts.length === 0) {
    result.push("*No agent attempts recorded yet.*\n");
  } else {
    result.push("| # | Agent | Status / Outcome | Duration | Diagnostic / Error |");
    result.push("| :--- | :--- | :--- | :--- | :--- |");
    attempts.forEach((a: TimelineAttempt, idx: number) => {
      let dur = "-";
      if (a.started_at && a.finished_at) {
        const s = new Date(a.started_at).getTime();
        const f = new Date(a.finished_at).getTime();
        dur = Math.round((f - s) / 1000) + "s";
      }
      const err = a.error ? String(a.error).slice(0, 70).replace(/[\r\n]+/g, " ") : "None";
      result.push("| " + (idx + 1) + " | **" + String(a.agent ?? "") + "** | `" + (a.outcome || "unknown") + "` | " + dur + " | " + err + " |");
    });
    result.push("");
  }

  if (events.length > 0) {
    result.push("## Execution Events (" + events.length + ")\n");
    result.push("| Event ID | Event Type | Timestamp | Agent | Status | Details |");
    result.push("| :--- | :--- | :--- | :--- | :--- | :--- |");
    events.forEach((e: TimelineEvent) => {
      const reason = e.sanitized_reason ? String(e.sanitized_reason).slice(0, 50).replace(/[\r\n]+/g, " ") : "-";
      const ts = e.timestamp ? String(e.timestamp).slice(11, 19) : "-";
      result.push("| " + String(e.event_id ?? "") + " | `" + String(e.event_type ?? "") + "` | " + ts + " | " + String(e.agent_name || "-") + " | `" + String(e.current_status ?? "") + "` | " + reason + " |");
    });
    result.push("");
  }

  return result.join("\n");
}

export function deactivate(): void {}
